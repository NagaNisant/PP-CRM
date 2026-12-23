import io
import time
import pytest
import openpyxl
from werkzeug.security import check_password_hash
from app import create_app
from app.core import db
from app.core.auth import hash_password
from app.modules.offers.importer import (
    generate_sample_excel_template,
    import_excel_offers,
    find_or_create_marketing_user,
)


@pytest.fixture
def app(tmp_path):
    test_db = tmp_path / "test.db"
    test_uploads = tmp_path / "uploads"
    app = create_app({
        "TESTING": True,
        "DATABASE": str(test_db),
        "UPLOAD_DIR": str(test_uploads),
        "SECRET_KEY": "test-secret",
        "ENABLE_SCHEDULER": False,
        "WTF_CSRF_ENABLED": False,
    })
    with app.app_context():
        db.execute(
            "INSERT INTO users (full_name, email, role, active, password_hash, created_at) "
            "VALUES ('Administrator', 'admin@process-pumps.com', 'admin', 1, ?, datetime('now'))",
            (hash_password("admin123"),)
        )
        db.get_db().commit()
    return app


@pytest.fixture
def client(app):
    return app.test_client()


def _login_admin(app, client):
    with client.session_transaction() as sess:
        with app.app_context():
            admin = db.q1("SELECT id FROM users WHERE role='admin'")
            sess["uid"] = admin["id"]
            sess["_csrf"] = "testcsrf"


def test_generate_sample_template():
    data = generate_sample_excel_template()
    assert data is not None
    wb = openpyxl.load_workbook(io.BytesIO(data))
    ws = wb.active
    assert ws.title == "Offers"
    headers = [cell.value for cell in ws[1]]
    assert "Offer" in headers
    assert "Customer" in headers
    assert "Person" in headers
    assert "Offered Price" in headers


def test_find_or_create_marketing_user(app):
    with app.app_context():
        uid, created, email, name = find_or_create_marketing_user("Asha Nair", "Gujarat")
        assert created is True
        assert email == "ashanair@gmail.com"
        assert name == "Asha Nair"

        u = db.q1("SELECT * FROM users WHERE id=?", (uid,))
        assert u["full_name"] == "Asha Nair"
        assert u["email"] == "ashanair@gmail.com"
        assert u["role"] == "marketing"
        assert check_password_hash(u["password_hash"], "12345678")

        uid2, created2, email2, name2 = find_or_create_marketing_user("Asha Nair")
        assert created2 is False
        assert uid2 == uid
        assert email2 == "ashanair@gmail.com"


def test_followup_offer_status_excludes_received_and_quantity_confirmation(app, client):
    _login_admin(app, client)

    # Create an offer first (including one with 'Received' status to test prefill fallback)
    with app.app_context():
        db.execute(
            "INSERT INTO customers (name, address, region) VALUES ('Test Cust', 'Addr', 'Gujarat')"
        )
        cid = db.q1("SELECT last_insert_rowid() AS id")["id"]
        db.execute(
            "INSERT INTO offers (customer_id, offer_no, base_no, offer_date, region, item_type, moc, "
            "quantity, quoted_value, currency, offer_pdf, assigned_engineer_id, rating, status, is_latest) "
            "VALUES (?, '5001', '5001', '2026-10-01', 'Gujarat', 'Pump', 'Metallic only', 'Multiple', "
            "100000, 'INR', 'offers/placeholder_offer.pdf', 1, 'A', 'Received', 1)",
            (cid,)
        )
        oid = db.q1("SELECT last_insert_rowid() AS id")["id"]
        db.get_db().commit()

    # Check /followups/new form
    r = client.get(f"/followups/new?offer_id={oid}")
    assert r.status_code == 200
    html = r.data.decode()
    assert "Offer status" in html
    assert "Received" not in html
    assert "Quantity Confirmation" not in html
    for st in ("LIVE", "Order Acquired", "Lost", "On Hold"):
        assert st in html

    # Check /followups/ filter dropdown too
    r_list = client.get("/followups/")
    assert r_list.status_code == 200
    list_html = r_list.data.decode()
    assert "Quantity Confirmation" not in list_html

    # Submitting 'Received' or 'Quantity Confirmation' to /followups/new must fail validation
    for bad_status in ("Received", "Quantity Confirmation"):
        r_bad = client.post("/followups/new", data={
            "_csrf": "testcsrf",
            "offer_id": str(oid),
            "followup_date": "2026-10-02",
            "mode": "Phone call",
            "notes": "Followed up",
            "status": bad_status,
            "next_followup_date": "2026-10-10",
        })
        assert r_bad.status_code == 200
        assert b"Choose one of the listed options" in r_bad.data

    # Valid status succeeds
    r_ok = client.post("/followups/new", data={
        "_csrf": "testcsrf",
        "offer_id": str(oid),
        "followup_date": "2026-10-02",
        "mode": "Phone call",
        "notes": "Confirmed order",
        "status": "Order Acquired",
        "next_followup_date": "2026-10-10",
    })
    assert r_ok.status_code == 302


def test_offer_quantity_multiple_ui_and_validation(app, client):
    _login_admin(app, client)

    # /offers/new and /offers/edit-offer must render the Multiple option
    new_html = client.get("/offers/new").data.decode()
    assert 'data-qty-multiple="quantity"' in new_html
    assert "Multiple" in new_html

    edit_sel_html = client.get("/offers/edit-offer").data.decode()
    assert 'data-qty-multiple="quantity"' in edit_sel_html

    # Create offer with quantity = "Multiple" (case-insensitive)
    r_create = client.post("/offers/new", data={
        "_csrf": "testcsrf",
        "cust_name": "Acme Pumps Ltd",
        "cust_address": "MIDC Pune",
        "person_name": "Suresh Rao",
        "designation": "Purchase Manager",
        "mobile": "9876543210",
        "email": "suresh@acmepumps.com",
        "offer_no": "6001",
        "offer_date": "2026-10-01",
        "region": "Maharashtra",
        "item_type": "Pump",
        "moc": "Metallic only",
        "quantity": "multiple",
        "quoted_value": "250000",
        "currency": "INR",
        "offer_pdf": (io.BytesIO(b"%PDF-1.4 dummy"), "offer6001.pdf"),
        "status": "LIVE",
        "rating": "A",
    }, content_type="multipart/form-data")
    assert r_create.status_code == 302

    with app.app_context():
        o = db.q1("SELECT * FROM offers WHERE offer_no='6001'")
        assert o is not None
        assert o["quantity"] == "Multiple"

    # Invalid text in quantity should fail validation
    r_bad = client.post("/offers/new", data={
        "_csrf": "testcsrf",
        "cust_name": "Acme Pumps Ltd",
        "cust_address": "MIDC Pune",
        "person_name": "Suresh Rao",
        "designation": "Purchase Manager",
        "mobile": "9876543210",
        "email": "suresh@acmepumps.com",
        "offer_no": "6002",
        "offer_date": "2026-10-01",
        "region": "Maharashtra",
        "item_type": "Pump",
        "moc": "Metallic only",
        "quantity": "invalid_text",
        "quoted_value": "250000",
        "currency": "INR",
        "offer_pdf": (io.BytesIO(b"%PDF-1.4 dummy"), "offer6002.pdf"),
        "status": "LIVE",
        "rating": "A",
    }, content_type="multipart/form-data")
    assert r_bad.status_code == 200
    assert b"Enter a whole number or" in r_bad.data

    # Offers list renders Multiple cleanly
    list_html = client.get("/offers/").data.decode()
    assert "6001" in list_html
    assert "Multiple" in list_html


def test_import_sample_excel_and_reupload_idempotent(app):
    with app.app_context():
        data = generate_sample_excel_template()
        res = import_excel_offers(io.BytesIO(data), current_user_id=1)
        assert res["ok"] is True
        assert res["created_offers"] == 17
        assert res["total_rows"] == 17

        expected_engineers = ["Asha Nair", "Rohan Das", "Meera Joshi", "Arjun Sethi", "Nikhil B"]
        for eng in expected_engineers:
            clean = eng.replace(" ", "").lower() + "@gmail.com"
            u = db.q1("SELECT * FROM users WHERE lower(email)=lower(?)", (clean,))
            assert u is not None, f"User with email {clean} should exist"
            assert u["role"] == "marketing"
            assert check_password_hash(u["password_hash"], "12345678")

        # Offer 1040 has 'Multiple' nos and 'Technical' price
        offer_1040 = db.q1("SELECT * FROM offers WHERE offer_no='1040'")
        assert offer_1040 is not None
        assert offer_1040["quantity"] == "Multiple"
        assert offer_1040["quoted_value"] is None      # "Technical" = no price yet, never invented
        assert offer_1040["moc"] == "Metallic only"

        # Offer 1026 has M/NM -> Both Metallic and Non-Metallic
        offer_1026 = db.q1("SELECT * FROM offers WHERE offer_no='1026'")
        assert offer_1026["moc"] == "Both Metallic and Non-Metallic"
        assert offer_1026["quantity"] == "Multiple"

        # Offer 1030 has NM -> Non-Metallic only, numeric quantity 3
        offer_1030 = db.q1("SELECT * FROM offers WHERE offer_no='1030'")
        assert offer_1030["moc"] == "Non-Metallic only"
        assert str(offer_1030["quantity"]) == "3"

        cust_count_before = db.q1("SELECT COUNT(*) AS n FROM customers")["n"]
        contact_count_before = db.q1("SELECT COUNT(*) AS n FROM customers_contacts")["n"]
        user_count_before = db.q1("SELECT COUNT(*) AS n FROM users")["n"]

        # Re-upload exact same workbook twice via importer -> 0 errors, 0 duplicates
        res2 = import_excel_offers(io.BytesIO(data), current_user_id=1)
        assert res2["ok"] is True
        assert res2["updated_offers"] == 17
        assert res2["created_offers"] == 0
        assert len(res2["created_users"]) == 0

        res3 = import_excel_offers(io.BytesIO(data), current_user_id=1)
        assert res3["ok"] is True
        assert res3["updated_offers"] == 17
        assert res3["created_offers"] == 0

        assert db.q1("SELECT COUNT(*) AS n FROM offers")["n"] == 17
        assert db.q1("SELECT COUNT(*) AS n FROM customers")["n"] == cust_count_before
        assert db.q1("SELECT COUNT(*) AS n FROM customers_contacts")["n"] == contact_count_before
        assert db.q1("SELECT COUNT(*) AS n FROM users")["n"] == user_count_before


def test_different_excel_formats_and_edge_cases(app, client):
    _login_admin(app, client)

    # 1. Title rows + reordered columns + extra columns ("Corporation", "Rate") + formula errors + duplicate offer_no inside same file
    wb = openpyxl.Workbook()
    ws_empty = wb.active
    ws_empty.title = "Cover"
    ws_data = wb.create_sheet("Sales Data")
    ws_data.append(["Process Pumps (I) Pvt Ltd - Weekly Offer Log"])
    ws_data.append([])
    ws_data.append(["Person", "Customer", "Offer", "Nos", "Offered Price", "Region", "Corporation", "Rate", "MOC", "Enq Received", "Offer Sent on"])
    ws_data.append(["R. K. Verma", "Alpha Chemical Ltd", "7001", "Multiple", "Rs. 1,50,000/-", "Madhya Pradhesh", "CorpA", "100", "M/NM", "01-Oct-2026", "05-Oct-2026"])
    ws_data.append(["r. k. verma", "Alpha Chemical Ltd", "7001", "5", "#N/A", "Madhya Pradesh", "CorpA", "100", "M", 46296, 46300])  # duplicate offer_no + Excel serial dates + case-insensitive user
    ws_data.append(["---", None, None, None, None, None, None, None, None, None, None])  # missing everything except punctuation person
    ws_data.append(["Meena Iyer", "Beta Industries", "7002A", "mult", "Technical", "Tamilnadu", "CorpB", "200", "NM", "10/10/2026", "09/10/2026"])  # offer_date < enquiry_date: kept and flagged
    buf = io.BytesIO()
    wb.save(buf)

    r1 = client.post("/offers/upload-excel", data={
        "_csrf": "testcsrf",
        "excel_file": (io.BytesIO(buf.getvalue()), "reordered.xlsm"),
    }, content_type="multipart/form-data")
    assert r1.status_code == 200
    assert b"Import Completed Successfully" in r1.data

    # Upload the exact same .xlsm again -> no error, updates cleanly
    r1_dup = client.post("/offers/upload-excel", data={
        "_csrf": "testcsrf",
        "excel_file": (io.BytesIO(buf.getvalue()), "reordered.xlsm"),
    }, content_type="multipart/form-data")
    assert r1_dup.status_code == 200
    assert b"Import Completed Successfully" in r1_dup.data

    with app.app_context():
        o7001 = db.q1("SELECT * FROM offers WHERE offer_no='7001'")
        assert o7001 is not None
        assert str(o7001["quantity"]) == "5"  # updated by second row in same sheet
        assert o7001["moc"] == "Metallic only"
        o7002a = db.q1("SELECT * FROM offers WHERE offer_no='7002A'")
        assert o7002a["quantity"] == "Multiple"
        assert o7002a["region"] == "Tamil Nadu"
        assert (o7002a["enquiry_date"], o7002a["offer_date"]) == ("2026-10-10", "2026-10-09")
        assert o7001["quoted_value"] == 150000          # "#N/A" in the later row does not wipe the price
        assert db.q1("SELECT COUNT(*) AS n FROM offers")["n"] == 2      # the "---" row is not an offer
        rk_users = db.q("SELECT * FROM users WHERE lower(full_name)='r. k. verma'")
        assert len(rk_users) == 1
        assert rk_users[0]["email"] == "rkverma@gmail.com"

    # 2. CSV upload (UTF-8 BOM)
    csv_bytes = (
        "\ufeffOffer,Customer,Enquiry Type,Region,Enq Received,Offer Sent on,Item,Nos,Offered Price,Currency,Rating,MOC,Person,Status\n"
        "8001,Gamma Corp,Portal,Gujarat,01-10-2026,02-10-2026,Pump+Spares,Multiple,950000,INR,A,M,Anil Desai,LIVE\n"
        "8002,Delta Foods,Phone,Kerala,02-10-2026,03-10-2026,Spare,3,45000,INR,B,NM,Anil Desai,Lost\n"
    ).encode("utf-8")
    r_csv = client.post("/offers/upload-excel", data={
        "_csrf": "testcsrf",
        "excel_file": (io.BytesIO(csv_bytes), "offers.csv"),
    }, content_type="multipart/form-data")
    assert r_csv.status_code == 200
    assert b"Import Completed Successfully" in r_csv.data
    with app.app_context():
        assert db.q1("SELECT quantity FROM offers WHERE offer_no='8001'")["quantity"] == "Multiple"
        assert db.q1("SELECT status FROM offers WHERE offer_no='8002'")["status"] == "Lost"

    # 3. HTML table exported as .xls
    html_xls = (
        "<html><body><table>"
        "<tr><th>Offer</th><th>Customer</th><th>Region</th><th>Nos</th><th>Person</th></tr>"
        "<tr><td>8101</td><td>Epsilon Ltd</td><td>Karnataka</td><td>Multiple</td><td>Priya Nair</td></tr>"
        "</table></body></html>"
    ).encode("utf-8")
    r_html_xls = client.post("/offers/upload-excel", data={
        "_csrf": "testcsrf",
        "excel_file": (io.BytesIO(html_xls), "erp_export.xls"),
    }, content_type="multipart/form-data")
    assert r_html_xls.status_code == 200
    assert b"Import Completed Successfully" in r_html_xls.data
    with app.app_context():
        assert db.q1("SELECT quantity FROM offers WHERE offer_no='8101'")["quantity"] == "Multiple"

    # 4. XML SpreadsheetML .xls
    xml_xls = (
        '<?xml version="1.0"?>'
        '<Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet" xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet">'
        '<Worksheet ss:Name="Sheet1"><Table>'
        '<Row><Cell><Data ss:Type="String">Offer</Data></Cell><Cell><Data ss:Type="String">Customer</Data></Cell><Cell><Data ss:Type="String">Nos</Data></Cell><Cell><Data ss:Type="String">Person</Data></Cell></Row>'
        '<Row><Cell><Data ss:Type="String">8201</Data></Cell><Cell><Data ss:Type="String">Zeta Works</Data></Cell><Cell><Data ss:Type="String">Multiple</Data></Cell><Cell><Data ss:Type="String">Rohit Sen</Data></Cell></Row>'
        '</Table></Worksheet></Workbook>'
    ).encode("utf-8")
    r_xml_xls = client.post("/offers/upload-excel", data={
        "_csrf": "testcsrf",
        "excel_file": (io.BytesIO(xml_xls), "legacy_xml.xls"),
    }, content_type="multipart/form-data")
    assert r_xml_xls.status_code == 200
    assert b"Import Completed Successfully" in r_xml_xls.data
    with app.app_context():
        assert db.q1("SELECT quantity FROM offers WHERE offer_no='8201'")["quantity"] == "Multiple"

    # 5. Binary OLE2 .xls returns friendly error without HTTP 500
    biff_xls = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 100
    r_biff = client.post("/offers/upload-excel", data={
        "_csrf": "testcsrf",
        "excel_file": (io.BytesIO(biff_xls), "old_binary.xls"),
    }, content_type="multipart/form-data")
    assert r_biff.status_code == 200
    assert b"Import Completed Successfully" not in r_biff.data
    assert b"Legacy binary .xls format is not supported directly" in r_biff.data

    # 6. Corrupted file returns friendly error without HTTP 500
    r_bad = client.post("/offers/upload-excel", data={
        "_csrf": "testcsrf",
        "excel_file": (io.BytesIO(b"not an excel file at all"), "corrupt.xlsx"),
    }, content_type="multipart/form-data")
    assert r_bad.status_code == 200
    assert b"Import Completed Successfully" not in r_bad.data
    assert b"Error processing Excel file" in r_bad.data


def test_bulk_excel_upload_and_reupload(app, client):
    _login_admin(app, client)

    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet("Bulk")
    ws.append([
        "Offer", "Customer", "Enquiry Type", "Region", "Enq Received",
        "Offer Sent on", "Item", "Nos", "Offered Price", "Currency",
        "Rating", "MOC", "Person", "Status", "Month"
    ])
    total_rows = 1500
    engineers = [f"Engineer {i}" for i in range(1, 26)]
    customers = [f"Bulk Customer {i} Pvt Ltd" for i in range(1, 151)]
    regions = ["Gujarat", "Maharashtra", "Karnataka", "Tamil Nadu", "North East", "Rajasthan"]
    for i in range(1, total_rows + 1):
        ws.append([
            f"B{10000 + i}",
            customers[i % len(customers)],
            "E-Mail" if i % 2 == 0 else "Tender",
            regions[i % len(regions)],
            "01-10-2026",
            "03-10-2026",
            "Pump" if i % 3 else "Spare",
            "Multiple" if i % 4 == 0 else (i % 5 + 1),
            "Technical" if i % 10 == 0 else 100000 + i * 100,
            "INR",
            "OA" if i % 20 == 0 else ("A" if i % 2 == 0 else "B"),
            "M" if i % 2 == 0 else "M/NM",
            engineers[i % len(engineers)],
            "",
            "2026-10",
        ])

    buf = io.BytesIO()
    wb.save(buf)
    payload = buf.getvalue()

    t0 = time.perf_counter()
    r1 = client.post("/offers/upload-excel", data={
        "_csrf": "testcsrf",
        "excel_file": (io.BytesIO(payload), "bulk_1500.xlsx"),
    }, content_type="multipart/form-data")
    elapsed1 = time.perf_counter() - t0
    assert r1.status_code == 200
    assert b"Import Completed Successfully" in r1.data
    assert b"1500" in r1.data
    assert elapsed1 < 15.0, f"Bulk upload took too long: {elapsed1:.2f}s"

    with app.app_context():
        assert db.q1("SELECT COUNT(*) AS n FROM offers")["n"] == total_rows
        assert db.q1("SELECT COUNT(*) AS n FROM offers WHERE quantity='Multiple'")["n"] == total_rows // 4
        assert db.q1("SELECT COUNT(*) AS n FROM users WHERE role='marketing'")["n"] == 25

    # Re-upload entire 1,500-row workbook -> should update all 1,500 with 0 duplicates and 0 errors
    t1 = time.perf_counter()
    r2 = client.post("/offers/upload-excel", data={
        "_csrf": "testcsrf",
        "excel_file": (io.BytesIO(payload), "bulk_1500.xlsx"),
    }, content_type="multipart/form-data")
    elapsed2 = time.perf_counter() - t1
    assert r2.status_code == 200
    assert b"Import Completed Successfully" in r2.data
    assert elapsed2 < 15.0, f"Bulk re-upload took too long: {elapsed2:.2f}s"

    with app.app_context():
        assert db.q1("SELECT COUNT(*) AS n FROM offers")["n"] == total_rows
        assert db.q1("SELECT COUNT(*) AS n FROM users WHERE role='marketing'")["n"] == 25
        up = db.q1("SELECT id FROM excel_uploads ORDER BY id DESC LIMIT 1")

    # Deleting bulk 1,500-row upload works cleanly without hitting SQLite variable limits
    r_del = client.post(f"/offers/upload-excel/{up['id']}/delete", data={"_csrf": "testcsrf"}, follow_redirects=True)
    assert r_del.status_code == 200
    with app.app_context():
        assert db.q1("SELECT COUNT(*) AS n FROM offers")["n"] == 0


def test_uploaded_excel_list_open_and_delete_removes_dashboard_data(app, client):
    _login_admin(app, client)

    # Create one manual offer (Rating A) that should remain untouched when Excel sheet is deleted
    with app.app_context():
        db.execute("INSERT INTO customers (name, address, region) VALUES ('Manual Cust', 'Pune', 'Maharashtra')")
        cid = db.q1("SELECT last_insert_rowid() AS id")["id"]
        db.execute(
            "INSERT INTO offers (customer_id, offer_no, base_no, offer_date, region, item_type, moc, "
            "quantity, quoted_value, currency, offer_pdf, assigned_engineer_id, rating, status, is_latest) "
            "VALUES (?, '9001', '9001', '2026-10-01', 'Maharashtra', 'Pump', 'Metallic only', '2', "
            "50000, 'INR', 'offers/placeholder_offer.pdf', 1, 'A', 'LIVE', 1)",
            (cid,)
        )
        db.get_db().commit()

    # Upload an Excel sheet with 2 offers (Rating A + Rating B)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Offer", "Customer", "Region", "Nos", "Offered Price", "Rating", "Person"])
    ws.append(["9101", "Excel Cust One", "Gujarat", "Multiple", 200000, "A", "Neha Kulkarni"])
    ws.append(["9102", "Excel Cust Two", "Karnataka", "3", 300000, "B", "Neha Kulkarni"])
    buf = io.BytesIO()
    wb.save(buf)
    raw_xlsx = buf.getvalue()

    r_up = client.post("/offers/upload-excel", data={
        "_csrf": "testcsrf",
        "excel_file": (io.BytesIO(raw_xlsx), "october_batch.xlsx"),
    }, content_type="multipart/form-data")
    assert r_up.status_code == 200
    html = r_up.data.decode()
    assert "Uploaded Excel Sheets" in html
    assert "october_batch.xlsx" in html

    # Dashboard now includes offers 9101 (A) and 9102 (B)
    dash_before = client.get("/analytics/offers?rating=A").data.decode()
    assert "9101" in dash_before
    assert "9001" in dash_before
    dash_b_before = client.get("/analytics/offers?rating=B").data.decode()
    assert "9102" in dash_b_before

    with app.app_context():
        up = db.q1("SELECT * FROM excel_uploads WHERE filename='october_batch.xlsx'")
        assert up is not None
        upload_id = up["id"]

    # Clicking the Excel sheet opens/returns the exact uploaded Excel file
    r_open = client.get(f"/offers/upload-excel/{upload_id}/open")
    assert r_open.status_code == 200
    assert r_open.data == raw_xlsx
    assert "october_batch.xlsx" in r_open.headers.get("Content-Disposition", "")

    # Non-admin cannot open or delete uploaded sheets
    with client.session_transaction() as sess:
        with app.app_context():
            mkt = db.q1("SELECT id FROM users WHERE role='marketing' LIMIT 1")
            sess["uid"] = mkt["id"]
    assert client.get(f"/offers/upload-excel/{upload_id}/open").status_code == 403
    assert client.post(f"/offers/upload-excel/{upload_id}/delete", data={"_csrf": "testcsrf"}).status_code == 403

    # Log back in as admin and click the cross (delete) button
    _login_admin(app, client)
    r_del = client.post(f"/offers/upload-excel/{upload_id}/delete", data={"_csrf": "testcsrf"}, follow_redirects=True)
    assert r_del.status_code == 200
    del_html = r_del.data.decode()
    assert "Removed &#39;october_batch.xlsx&#39;" in del_html or "Removed 'october_batch.xlsx'" in del_html

    # Opening deleted sheet now returns 404, and sheet is gone from DB & UI
    assert client.get(f"/offers/upload-excel/{upload_id}/open").status_code == 404
    with app.app_context():
        assert db.q1("SELECT * FROM excel_uploads WHERE id=?", (upload_id,)) is None
        assert db.q1("SELECT * FROM offers WHERE offer_no='9101'") is None
        assert db.q1("SELECT * FROM offers WHERE offer_no='9102'") is None
        assert db.q1("SELECT * FROM offers WHERE offer_no='9001'") is not None

    # Dashboard no longer contains the deleted sheet's data, while manual offer 9001 remains
    dash_after_a = client.get("/analytics/offers?rating=A").data.decode()
    assert "9101" not in dash_after_a
    assert "9001" in dash_after_a
    dash_after_b = client.get("/analytics/offers?rating=B").data.decode()
    assert "9102" not in dash_after_b


def test_web_upload_admin_and_permissions(app, client):
    r = client.get("/offers/upload-excel")
    assert r.status_code == 302

    _login_admin(app, client)

    r = client.get("/offers/upload-excel")
    assert r.status_code == 200
    assert b"Upload Excel Data" in r.data
    assert b"Download Sample Template" in r.data

    r_tmpl = client.get("/offers/download-template")
    assert r_tmpl.status_code == 200
    assert r_tmpl.mimetype == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    excel_bytes = generate_sample_excel_template()
    r_post = client.post("/offers/upload-excel", data={
        "_csrf": "testcsrf",
        "excel_file": (io.BytesIO(excel_bytes), "sample.xlsx"),
    }, content_type="multipart/form-data")
    assert r_post.status_code == 200
    assert b"Import Completed Successfully" in r_post.data

    with client.session_transaction() as sess:
        with app.app_context():
            mkt = db.q1("SELECT id FROM users WHERE role='marketing' LIMIT 1")
            sess["uid"] = mkt["id"]
            sess["_csrf"] = "testcsrf"

    r_forbidden = client.get("/offers/upload-excel")
    assert r_forbidden.status_code == 403


HEAD = ["Offer no", "Customer", "Enquiry Type", "Region", "Enq Received on", "Offer Sent on", "Item", "Nos",
        "Offered Price", "Curency", "Rating", "MOC", "Person", "Status", "Month"]


def _book(*sheets):
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for title, rows in sheets:
        ws = wb.create_sheet(title)
        ws.append(HEAD)
        for r in rows:
            ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _full(no, cust, **kw):
    row = dict(zip(HEAD, [no, cust, "E-mail", "Gujarat", "01-10-2026", "02-10-2026", "Pump", 2, 1000, "INR", "B", "M", "Asha Rao"]))
    row.update(kw)
    return [row.get(h) for h in HEAD]


def _offer(no):
    return db.q1("SELECT * FROM offers WHERE offer_no=?", (no,))


def test_blank_cells_are_never_invented(app):
    with app.app_context():
        res = import_excel_offers(io.BytesIO(_book(("Jan", [["1", "Blank Co"]]))))
        assert res["ok"] and res["created_offers"] == 1
        o = _offer("1")
        for f in ("contact_id", "offer_date", "region", "enquiry_no", "enquiry_date", "enquiry_mode", "item_type", "moc",
                  "quantity", "quoted_value", "offer_pdf", "assigned_engineer_id", "rating", "next_followup_date"):
            assert o[f] is None, f
        assert (o["status"], o["currency"], o["dummy_fields"]) == ("LIVE", "INR", "currency")
        cust = db.q1("SELECT * FROM customers")
        assert cust["address"] is None and cust["region"] is None
        assert db.q("SELECT * FROM customers_contacts") == []
        assert res["blank_fields"]["Price"] == 1 and res["warnings"] == []


def test_unrecognised_values_are_left_blank_and_reported(app):
    with app.app_context():
        res = import_excel_offers(io.BytesIO(_book(("Feb", [
            _full("1", "A", Rating=20777, MOC="Titanium", Item="Motor", Region="Atlantis", **{"Enquiry Type": "WhatsApp"}),
            _full("2", "B", Region="Andha Pradesh", Nos="Multple", Rating="Technical", **{"Offered Price": "Technical"}),
            _full("3", "C", **{"Offer Sent on": "02-072026"}),
        ]))))
        o = _offer("1")
        assert [o[f] for f in ("rating", "moc", "item_type", "region", "enquiry_mode")] == [None] * 5
        assert res["warnings"][0]["where"] == "Feb, row 2"
        assert "Rating not recognised: 20777" in res["warnings"][0]["issues"]
        assert len(res["warnings"][0]["issues"]) == 5
        o = _offer("2")
        assert (o["region"], o["quantity"], o["quoted_value"], o["rating"]) == ("Andhra Pradesh", "Multiple", None, None)
        assert _offer("3")["offer_date"] is None
        assert [w["offer_no"] for w in res["warnings"]] == ["1", "3"]


def test_total_rows_and_reused_numbers_are_not_imported(app):
    total = [None] * 8 + [999999]
    with app.app_context():
        res = import_excel_offers(io.BytesIO(_book(
            ("Jan", [_full("10", "First Co"), _full("10", "Second Co"), total]),
            ("Feb", [_full("11", "Third Co"), _full("11", "third  co", Rating="A"), ["12"], [None, "No Number Co"], total]),
        )))
        assert res["created_offers"] == 2
        assert [(r["where"], r["offer_no"]) for r in res["not_imported"]] == [
            ("Jan, row 3", "10"), ("Jan, row 4", ""), ("Feb, row 4", "12"), ("Feb, row 5", ""), ("Feb, row 6", "")]
        assert "Jan, row 2" in res["not_imported"][0]["reason"]
        assert db.q1("SELECT c.name FROM offers o JOIN customers c ON c.id=o.customer_id WHERE offer_no='10'")["name"] == "First Co"
        assert _offer("11")["rating"] == "A"        # same customer: the later row updates the offer
        assert db.q1("SELECT SUM(quoted_value) AS v FROM offers")["v"] == 2000


def test_reupload_keeps_crm_edits_and_clears_old_invented_values(app):
    data = _book(("Jan", [["1", "Blank Co"]]))
    with app.app_context():
        import_excel_offers(io.BytesIO(data))
        db.execute("UPDATE offers SET rating='A', status='Lost', quoted_value=85000, next_followup_date='2027-01-01', "
                   "dummy_fields='quoted_value,next_followup_date'")
        assert import_excel_offers(io.BytesIO(data))["updated_offers"] == 1
        o = _offer("1")
        assert (o["rating"], o["status"]) == ("A", "Lost")
        assert (o["quoted_value"], o["next_followup_date"]) == (None, None)


def test_two_simultaneous_uploads_do_not_duplicate(app):
    import threading
    data = _book(("Jan", [_full(str(i), "Cust %d" % i) for i in range(1, 201)]))
    results, gate = [], threading.Barrier(2)

    def run():
        with app.app_context():
            gate.wait()
            results.append(import_excel_offers(io.BytesIO(data)))

    threads = [threading.Thread(target=run) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert all(r["ok"] for r in results), results
    assert sorted(r["created_offers"] for r in results) == [0, 200]
    with app.app_context():
        assert db.q1("SELECT COUNT(*) AS n FROM offers")["n"] == 200


def test_imported_offer_with_blanks_can_be_viewed_and_edited(app, client):
    _login_admin(app, client)
    r = client.post("/offers/upload-excel", data={"_csrf": "testcsrf", "excel_file": (io.BytesIO(_book(
        ("Jan", [["1", "Blank Co"], _full("2", "X", Rating="20777"), _full("2", "Y")]))), "r.xlsx")},
        content_type="multipart/form-data")
    html = r.data.decode()
    assert "Rows Not Imported (1)" in html and "Imported, Please Check (1)" in html and "Left blank in the CRM" in html
    with app.app_context():
        oid = _offer("1")["id"]
    for url in ("/", "/offers/", "/offers/%d" % oid, "/offers/%d/edit" % oid, "/offers/export.xlsx", "/customers/",
                "/analytics/offers?rating=B", "/offers/get-offer-data?id=%d" % oid):
        assert client.get(url).status_code == 200, url
    form = {"_csrf": "testcsrf", "cust_name": "Blank Co", "offer_no": "1", "currency": "INR", "rating": "C", "status": "Lost"}
    client.post("/offers/%d/edit" % oid, data=form)
    with app.app_context():
        o = _offer("1")
        assert (o["rating"], o["status"], o["contact_id"]) == ("C", "Lost", None)
        assert db.q("SELECT * FROM customers_contacts") == []
    # a required value that IS filled in still cannot be wiped
    client.post("/offers/%d/edit" % oid, data=dict(form, cust_name="", rating="D"))
    with app.app_context():
        assert _offer("1")["rating"] == "C"


def test_offers_export_has_one_tab_per_month(app, client):
    _login_admin(app, client)

    def export(query=""):
        r = client.get("/offers/export.xlsx" + query)
        assert r.status_code == 200
        wb = openpyxl.load_workbook(io.BytesIO(r.data))
        out = {}
        for ws in wb:
            rows = list(ws.iter_rows(values_only=True))
            col = rows[0].index("Offer no")
            out[ws.title] = [row[col] for row in rows[1:]]
        return out

    assert export() == {"Offers": []}
    dates = {"1": "20-02-2026", "2": "05-01-2027", "3": "10-01-2026", "4": None, "5": "03-02-2026", "6": "31-12-2025"}
    with app.app_context():
        import_excel_offers(io.BytesIO(_book(("All", [
            _full(n, "Cust " + n, **{"Offer Sent on": d, "Enq Received on": None}) for n, d in dates.items()]))))
    got = export()
    assert list(got.items()) == [("Dec-25", ["6"]), ("Jan-26", ["3"]), ("Feb-26", ["1", "5"]), ("Jan-27", ["2"]),
                                 ("No offer date", ["4"])]
    assert export("?sort=offer_no&dir=desc")["Feb-26"] == ["5", "1"]       # a sort chosen on screen is kept
    head = [c.value for c in openpyxl.load_workbook(io.BytesIO(client.get("/offers/export.xlsx").data))["Jan-26"][1]]
    assert head[:15] == ["Offer no", "Customer", "Enquiry Type", "Region", "Enq Received on", "Offer Sent on",
                         "Item", "Nos", "Offered Price", "Currency", "Rating", "MOC", "Person", "Status", "Month"]
    from app.core.excel import _natural
    assert sorted(["1000A", "1000", "0999", "B2", "99"], key=_natural) == ["99", "0999", "1000", "1000A", "B2"]
    assert list(export("?_f=1&f_offer_date_from=2026-02-01&f_offer_date_to=2026-02-28")) == ["Feb-26"]


def test_contacts_invented_by_older_imports_are_not_linked(app):
    with app.app_context():
        for i, (name, mail, marks) in enumerate([
                ("Amit Verma", "procurement@a.com", None), ("Someone", "x@b.com", "person_name,email"),
                ("Amit Verma", "amit@c.com", None)], start=1):
            db.execute("INSERT INTO customers (id, name) VALUES (?, ?)", (i, "Cust %d" % i))
            db.execute("INSERT INTO customers_contacts (id, customers_id, person_name, email, dummy_fields) VALUES (?,?,?,?,?)",
                       (i, i, name, mail, marks))
        import_excel_offers(io.BytesIO(_book(("Jan", [_full(str(i), "Cust %d" % i) for i in (1, 2, 3)]))))
        assert [_offer(n)["contact_id"] for n in "123"] == [None, None, 3]     # only the genuine contact


def test_export_repeats_the_register_as_written(app, client):
    from datetime import datetime
    _login_admin(app, client)
    jan, late = datetime(2026, 1, 5), datetime(2026, 2, 3)
    rows = [
        ["1", "Alpha  LTD", "WhatsApp", "Andha Pradesh", jan, jan, "Motor", 2, 1500.5, None, 20777, "Ti", "Ravi KK", None, None],
        ["2", "ALPHA Ltd", "E-Mail", "Gujarat", jan, late, "Pump+Spare", "Multiple", "Technical", "INR", "OA", "M/NM", None, None, None],
        ["3", "Beta", "E-mail", "Kerala", jan, None, "Spares", 1, 99, "INR", "B", "NM", "Asha Rao", None, None],
    ]
    want = [[("Alpha LTD" if c == "Alpha  LTD" else c) for c in r] for r in rows]

    def export():
        wb = openpyxl.load_workbook(io.BytesIO(client.get("/offers/export.xlsx").data))
        return {ws.title: [list(r) for r in ws.iter_rows(min_row=2, values_only=True)] for ws in wb}

    with app.app_context():
        db.execute("INSERT INTO users (full_name, email, role, active) VALUES ('Ravi K K', 'ravikk@gmail.com', 'marketing', 1)")
        import_excel_offers(io.BytesIO(_book(("January", rows))))
    got = export()
    assert list(got) == ["Jan-26"]                      # also the undated offer and the one dated in February
    assert [r[:15] for r in got["Jan-26"]] == want
    assert [r[15] for r in got["Jan-26"]] == ["LIVE", "Order Acquired", "LIVE"]

    # Values changed in the CRM win over the register's wording; a re-import with blanks keeps them.
    with app.app_context():
        db.execute("UPDATE offers SET rating='C', moc='Metallic only', status='Lost', quoted_value=2000 WHERE offer_no='1'")
    r = export()["Jan-26"][0]
    assert (r[8], r[10], r[11], r[13], r[2]) == (2000, "C", "M", "Lost", "WhatsApp")

    # Offers imported before register_data existed can be completed without touching anything else.
    with app.app_context():
        db.execute("UPDATE offers SET register_data=NULL")
        before = db.q("SELECT * FROM offers")
        db.get_db().commit()
        res = import_excel_offers(io.BytesIO(_book(("January", rows))), record_upload=False, only_register_data=True)
        assert res["ok"] and res["updated_offers"] == 3
        after = db.q("SELECT * FROM offers")
        assert all(r.pop("register_data") for r in after)
        [r.pop("register_data") for r in before]
        assert after == before
    got = export()["Jan-26"]
    assert [r[:15] for r in got[1:]] == want[1:] and got[0][10] == "C"


def test_duplicate_accounts_are_merged_and_then_refused(app):
    import sqlite3
    from app.modules.users.merge import merge_duplicate_users
    with app.app_context():
        db.execute("DROP INDEX uq_users_email")
        ids = []
        for name, mail, pw in [("Asha Rao", "asharao@gmail.com", "first-password"), ("Asha Rao", "AshaRao@gmail.com", "x"),
                               ("Asha  Rao", "asharao@gmail.com", "y"), ("Asha R", "ashar@gmail.com", "z")]:
            ids.append(db.execute("INSERT INTO users (full_name, email, role, active, password_hash) VALUES (?, ?, 'marketing', 1, ?)",
                                  (name, mail, hash_password(pw))).lastrowid)
        import_excel_offers(io.BytesIO(_book(("Jan", [_full("1", "A"), _full("2", "B")]))))
        used = _offer("1")["assigned_engineer_id"]
        assert used in ids[1:3]                                     # offers hang on a later copy ...
        db.execute("INSERT INTO offer_drafts (user_id, data, updated_at) VALUES (?, '{}', 'now')", (used,))
        db.execute("UPDATE offers SET created_by=?", (ids[2],))
        merged, not_merged = merge_duplicate_users()
        assert [(m["kept"], m["removed"]) for m in merged] == [(ids[0], ids[1:3])] and not_merged == []
        assert [r["id"] for r in db.q("SELECT id FROM users WHERE role='marketing' ORDER BY id")] == [ids[0], ids[3]]
        for no in "12":                                             # ... and move to the account that logs in
            o = _offer(no)
            assert o["assigned_engineer_id"] == o["created_by"] == ids[0]
            assert '"assigned_engineer_id": %d' % ids[0] in o["register_data"]
        assert db.q1("SELECT user_id FROM offer_drafts")["user_id"] == ids[0]
        assert check_password_hash(db.q1("SELECT password_hash FROM users WHERE id=?", (ids[0],))["password_hash"], "first-password")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO users (full_name, email) VALUES ('Copy', 'ASHARAO@gmail.com')")


def test_admin_changes_emails_and_users_only_their_password(app, client):
    with app.app_context():
        uid = db.execute("INSERT INTO users (full_name, email, role, active, password_hash) VALUES "
                         "('Asha Rao', 'asharao@gmail.com', 'marketing', 1, ?)", (hash_password("old-password"),)).lastrowid
        db.get_db().commit()

    def email():
        with app.app_context():
            return db.q1("SELECT email FROM users WHERE id=?", (uid,))["email"]

    form = {"_csrf": "testcsrf", "full_name": "Asha Rao", "role": "marketing", "active": "1", "password": ""}
    _login_admin(app, client)
    assert "/users/%d/edit" % uid in client.get("/users/").data.decode()        # Edit button on the row
    client.post("/users/%d/edit" % uid, data=dict(form, email="asha@company.com"))
    assert email() == "asha@company.com"
    r = client.post("/users/%d/edit" % uid, data=dict(form, email="ADMIN@process-pumps.com"))
    assert b"Already exists" in r.data and email() == "asha@company.com"

    client.post("/logout", data={"_csrf": "testcsrf"})
    client.get("/login")
    with client.session_transaction() as sess:
        token = sess["_csrf"]
    client.post("/login", data={"_csrf": token, "email": "asha@company.com", "password": "old-password"})
    client.get("/profile")
    with client.session_transaction() as sess:
        assert sess["uid"] == uid
        token = sess["_csrf"]
    client.post("/profile", data={"_csrf": token, "current_password": "old-password", "email": "me@else.com",
                                  "new_password": "new-password", "confirm_password": "new-password"})
    assert client.post("/users/%d/edit" % uid, data=dict(form, _csrf=token, email="me@else.com")).status_code == 403
    assert email() == "asha@company.com"
    with app.app_context():
        assert check_password_hash(db.q1("SELECT password_hash FROM users WHERE id=?", (uid,))["password_hash"], "new-password")
