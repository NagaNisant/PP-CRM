"""
importer.py - Excel / CSV importer for Offers and Marketing Engineers.
Handles Excel uploads (.xlsx, .xlsm, HTML/XML .xls, .csv) conforming to the Process Pumps CRM format.
Auto-creates marketing engineers if they don't exist:
  email: 'name'@gmail.com
  password: '12345678'
Fills missing / dummy data automatically, preserves 'Multiple' quantities,
supports idempotent re-uploads (upsert by offer_no), and optimizes bulk imports.
"""
import csv
import io
import random
import re
import uuid
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

import openpyxl
from flask import current_app
from werkzeug.utils import secure_filename

from app import choices as C
from app.core import db, uploads
from app.core.auth import hash_password
from app.core.util import now_iso, parse_date, split_offer_no, today_iso


EXCEL_ERRORS = {"#REF!", "#N/A", "#VALUE!", "#NAME?", "#DIV/0!", "#NUM!", "#NULL!", "#GETTING_DATA"}

REGION_SYNONYMS = {
    "karnataka": "Karnataka",
    "kerala": "Kerala",
    "tamil nadu": "Tamil Nadu",
    "tamilnadu": "Tamil Nadu",
    "andhra pradesh": "Andhra Pradesh",
    "andhra": "Andhra Pradesh",
    "maharashtra": "Maharashtra",
    "gujarat": "Gujarat",
    "madhya pradesh": "Madhya Pradesh",
    "madhya pradhesh": "Madhya Pradesh",
    "rajasthan": "Rajasthan",
    "north india": "North India",
    "north east": "North East",
    "international": "International",
}

DUMMY_NAMES = ["Rajesh Patel", "Amit Verma", "Suresh Kumar", "Sunil Joshi", "Praveen Rao", "V. K. Mehta"]
DUMMY_DESIGNATIONS = ["Manager - Purchase", "Commercial Head", "DGM - Procurement", "Senior Purchase Officer"]
DUMMY_PRICES = [85000.0, 175000.0, 320000.0, 680000.0, 1450000.0, 2600000.0]


def _clean_cell(val):
    """Return None for empty or Excel formula error values."""
    if val is None:
        return None
    if isinstance(val, str):
        s = val.strip()
        if not s or s.upper() in EXCEL_ERRORS:
            return None
        return s
    return val


def normalize_region(val):
    val = _clean_cell(val)
    if not val:
        return random.choice(C.REGIONS)
    s = str(val).strip().lower()
    for syn, canonical in REGION_SYNONYMS.items():
        if syn in s or s in syn:
            return canonical
    for reg in C.REGIONS:
        if reg.lower() in s:
            return reg
    return random.choice(C.REGIONS)


def normalize_moc(val):
    val = _clean_cell(val)
    if not val:
        return random.choice(C.MOC)
    s = str(val).strip().upper()
    if s in ("M", "METALLIC", "METALLIC ONLY"):
        return "Metallic only"
    if s in ("NM", "NON-METALLIC", "NON METALLIC", "NON-METALLIC ONLY"):
        return "Non-Metallic only"
    if "M/NM" in s or "NM/M" in s or "BOTH" in s:
        return "Both Metallic and Non-Metallic"
    return random.choice(C.MOC)


def normalize_item_type(val):
    val = _clean_cell(val)
    if not val:
        return random.choice(C.ITEM_TYPES)
    s = str(val).strip().lower()
    if "pump+spare" in s or "pump + spare" in s or "both" in s or ("pump" in s and "spare" in s):
        return "Both"
    if "pump" in s:
        return "Pump"
    if "spare" in s:
        return "Spare"
    return random.choice(C.ITEM_TYPES)


def normalize_enquiry_mode(val):
    val = _clean_cell(val)
    if not val:
        return random.choice(C.ENQUIRY_MODES)
    s = str(val).strip().lower()
    if "mail" in s:
        return "Email"
    if "verb" in s:
        return "Verbal"
    if "tend" in s:
        return "Tender"
    if "phone" in s or "call" in s:
        return "Phone"
    if "visit" in s:
        return "Visit"
    if "portal" in s:
        return "Portal"
    return random.choice(C.ENQUIRY_MODES)


def normalize_rating(val):
    val = _clean_cell(val)
    if not val:
        return random.choice(C.RATINGS)
    s = str(val).strip().upper()
    if s in ("A", "B", "C", "D"):
        return s
    if s == "OA":
        return "A"
    return random.choice(C.RATINGS)


def normalize_status(val, rating=None):
    rating_c = _clean_cell(rating)
    if rating_c and str(rating_c).strip().upper() == "OA":
        return "Order Acquired"
    val = _clean_cell(val)
    if not val:
        return "LIVE"
    s = str(val).strip()
    if s.upper() in ("OA", "ORDER ACQUIRED"):
        return "Order Acquired"
    if s.upper() in ("OPEN", "LIVE"):
        return "LIVE"
    for st in C.OFFER_STATUSES:
        if st.lower() == s.lower():
            return st
    return "LIVE"


def parse_excel_date(val):
    val = _clean_cell(val)
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, date):
        return val.isoformat()
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        if 1 <= float(val) <= 200000:
            try:
                d = datetime(1899, 12, 30) + timedelta(days=float(val))
                return d.strftime("%Y-%m-%d")
            except Exception:
                pass
        return None
    text = str(val).strip()
    parsed = parse_date(text)
    if parsed:
        return parsed.isoformat()
    for fmt in ("%Y/%m/%d", "%d-%b-%Y", "%d-%b-%y", "%d %b %Y", "%m/%d/%Y", "%m-%d-%Y"):
        try:
            return datetime.strptime(text[:20].split()[0], fmt).date().isoformat()
        except ValueError:
            continue
    return None


def parse_excel_money(val):
    val = _clean_cell(val)
    if val is None or val == "":
        return round(random.choice(DUMMY_PRICES), 2)
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return max(0.0, round(float(val), 2))
    s = str(val).strip()
    if s.lower() == "technical":
        return round(random.choice(DUMMY_PRICES), 2)
    s = re.sub(r"(?:INR|Rs\.?|USD|EUR|GBP|AED|₹|\$|€|£|/-)", "", s, flags=re.IGNORECASE)
    s = s.replace(",", "").strip()
    try:
        f = float(s)
        return max(0.0, round(f, 2))
    except ValueError:
        return round(random.choice(DUMMY_PRICES), 2)


def parse_excel_quantity(val):
    val = _clean_cell(val)
    if val is None or val == "":
        return random.randint(2, 6)
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return max(1, int(val))
    s = str(val).strip().lower()
    if s in ("multiple", "mult", "many", "all", "various"):
        return "Multiple"
    try:
        q = int(float(s.replace(",", "")))
        return max(1, q)
    except ValueError:
        return random.randint(2, 6)


def ensure_dummy_offer_pdf():
    """Ensure a valid placeholder PDF exists in UPLOAD_DIR/offers/placeholder_offer.pdf."""
    upload_dir = Path(current_app.config["UPLOAD_DIR"])
    offers_dir = upload_dir / "offers"
    offers_dir.mkdir(parents=True, exist_ok=True)
    target = offers_dir / "placeholder_offer.pdf"
    if not target.exists():
        pdf_bytes = (
            b"%PDF-1.4\n"
            b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
            b"2 0 obj<</Type/Pages/Count 1/Kids[3 0 R]>>endobj\n"
            b"3 0 obj<</Type/Page/MediaBox[0 0 612 792]/Parent 2 0 R/Resources<<>>>>endobj\n"
            b"xref\n0 4\n0000000000 65535 f\n0000000010 00000 n\n0000000053 00000 n\n0000000102 00000 n\n"
            b"trailer<</Size 4/Root 1 0 R>>\nstartxref\n178\n%%EOF\n"
        )
        target.write_bytes(pdf_bytes)
    return "offers/placeholder_offer.pdf"


def find_or_create_marketing_user(person_name, region=None, _cache=None, _pw_hash=None):
    """
    Find existing user or create a marketing engineer automatically:
      email: 'name'@gmail.com (spaces/punctuation stripped)
      password: '12345678'
      role: 'marketing'
    Returns (user_id, created_bool, email, name).
    """
    if _cache is None:
        rows = db.q("SELECT id, full_name, email FROM users")
        _cache = {
            "by_name": {" ".join((r["full_name"] or "").split()).lower(): r for r in rows if r.get("full_name")},
            "by_email": {(r["email"] or "").strip().lower(): r for r in rows if r.get("email")},
        }

    cleaned = _clean_cell(person_name)
    if not cleaned:
        existing = db.q1("SELECT id, full_name, email FROM users WHERE role='marketing' AND active=1 LIMIT 1")
        if existing:
            return existing["id"], False, existing["email"], existing["full_name"]
        cleaned = "Marketing Engineer"

    name = " ".join(str(cleaned).split())
    name_key = name.lower()
    if name_key in _cache["by_name"]:
        u = _cache["by_name"][name_key]
        return u["id"], False, u["email"], u["full_name"]

    clean_slug = re.sub(r"[^a-zA-Z0-9]", "", name).lower() or f"engineer{random.randint(100, 999)}"
    email = f"{clean_slug}@gmail.com"
    if email in _cache["by_email"]:
        u = _cache["by_email"][email]
        _cache["by_name"][name_key] = u
        return u["id"], False, u["email"], u["full_name"]

    candidate_email = email
    suffix = 1
    while candidate_email in _cache["by_email"]:
        suffix += 1
        candidate_email = f"{clean_slug}{suffix}@gmail.com"

    pw_hash = _pw_hash or hash_password("12345678")
    now = now_iso()
    mobile = f"98{random.randint(10000000, 99999999)}"
    reg_val = region or ""

    cur = db.execute(
        "INSERT INTO users (full_name, email, role, phone, regions, active, password_hash, created_at, updated_at) "
        "VALUES (?, ?, 'marketing', ?, ?, 1, ?, ?, ?)",
        (name, candidate_email, mobile, reg_val, pw_hash, now, now)
    )
    uid = cur.lastrowid
    u_rec = {"id": uid, "full_name": name, "email": candidate_email}
    _cache["by_name"][name_key] = u_rec
    _cache["by_email"][candidate_email.lower()] = u_rec
    return uid, True, candidate_email, name


def _match_header_key(val):
    """Map a normalized lowercase header label to a logical field key, or None."""
    if not val:
        return None
    if "mont" in val:
        return "month"
    if "stat" in val:
        return "status"
    if "offer" in val and any(k in val for k in ("sent", "date", "on")):
        return "offer_sent_on"
    if any(k in val for k in ("price", "offered pr", "value", "quoted", "amount")):
        return "offered_price"
    if "offer" in val and not any(k in val for k in ("sent", "date", "price", "val", "pdf", "stat", "month", "rem")):
        return "offer"
    if "customer" in val or "client" in val or "company" in val:
        return "customer"
    if "enq" in val and any(k in val for k in ("ty", "mode")):
        return "enquiry_type"
    if "enq" in val and any(k in val for k in ("rec", "date")):
        return "enq_received"
    if "enq" in val and ("no" in val or "rfq" in val):
        return "enquiry_no"
    if "region" in val or "zone" in val or "state" in val:
        return "region"
    if "item" in val or "scope" in val or "product" in val:
        return "item"
    if val in ("nos", "no.", "qty", "quantity") or any(k in val for k in ("nos", "qty", "quantity")):
        return "nos"
    if "cur" in val:
        return "currency"
    if val.startswith("rat") or "rating" in val:
        return "rating"
    if val in ("moc", "m.o.c", "m.o.c.") or "moc" in val or "material" in val:
        return "moc"
    if any(k in val for k in ("person", "engineer", "marketing", "owner", "sales")):
        return "person"
    return None


def map_columns(header_row):
    """
    Maps column indices from the header row based on column labels,
    with position-based fallbacks when unmapped columns don't collide.
    """
    mapping = {}
    for idx, cell in enumerate(header_row):
        val = str(cell or "").strip().lower()
        key = _match_header_key(val)
        if key and key not in mapping:
            mapping[key] = idx

    default_positions = {
        "offer": 0, "customer": 1, "enquiry_type": 2, "region": 3,
        "enq_received": 4, "offer_sent_on": 5, "item": 6, "nos": 7,
        "offered_price": 8, "currency": 9, "rating": 10, "moc": 11,
        "person": 12, "status": 13, "month": 14,
    }
    used_indices = set(mapping.values())
    for k, pos in default_positions.items():
        if k not in mapping and pos not in used_indices and len(header_row) > pos:
            mapping[k] = pos
            used_indices.add(pos)
    return mapping


def _find_header_and_rows(raw_rows):
    """
    Scan the first few non-empty rows to locate the header row (handles title/banner rows).
    Returns (header_row, data_rows_iter).
    """
    buffer = []
    for r in raw_rows:
        if r and any(_clean_cell(c) is not None for c in r):
            buffer.append(list(r))
            if len(buffer) >= 10:
                break

    if not buffer:
        return None, iter(())

    best_idx = 0
    best_hits = 0
    for idx, row in enumerate(buffer):
        hits = sum(1 for c in row if _match_header_key(str(c or "").strip().lower()) is not None)
        if hits > best_hits:
            best_hits = hits
            best_idx = idx

    # If at least 2 known header columns matched, treat that row as header
    header_idx = best_idx if best_hits >= 2 else 0
    header_row = buffer[header_idx]
    remaining_from_buffer = buffer[header_idx + 1:]

    def _iter_rest():
        for r in remaining_from_buffer:
            yield r
        for r in raw_rows:
            yield r

    return header_row, _iter_rest()


class _HTMLTableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self._in_row = False
        self._in_cell = False
        self._cur_row = []
        self._cur_cell = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t == "tr":
            self._in_row = True
            self._cur_row = []
        elif t in ("td", "th") and self._in_row:
            self._in_cell = True
            self._cur_cell = []

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("td", "th") and self._in_cell:
            self._in_cell = False
            self._cur_row.append("".join(self._cur_cell).strip())
        elif t == "tr" and self._in_row:
            self._in_row = False
            if self._cur_row:
                self.rows.append(self._cur_row)

    def handle_data(self, data):
        if self._in_cell:
            self._cur_cell.append(data)


def _parse_spreadsheetml_rows(raw_bytes):
    root = ET.fromstring(raw_bytes)
    rows = []
    for el in root.iter():
        if el.tag.endswith("Row"):
            row = []
            col_idx = 0
            for cell in el:
                if not cell.tag.endswith("Cell"):
                    continue
                idx_attr = None
                for k, v in cell.attrib.items():
                    if k.endswith("Index"):
                        idx_attr = int(v)
                        break
                if idx_attr is not None:
                    while col_idx < idx_attr - 1:
                        row.append(None)
                        col_idx += 1
                val = None
                for child in cell:
                    if child.tag.endswith("Data"):
                        val = child.text
                        break
                row.append(val)
                col_idx += 1
            if row:
                rows.append(row)
    return rows


def _read_tabular_rows(file_or_path, filename=None):
    """
    Yield rows from .xlsx, .xlsm, .csv, HTML-table .xls, or XML SpreadsheetML .xls.
    Returns (rows_generator, close_fn, raw_bytes, resolved_filename) or raises ValueError.
    """
    if hasattr(file_or_path, "read"):
        if hasattr(file_or_path, "seek"):
            try:
                file_or_path.seek(0)
            except Exception:
                pass
        raw_bytes = file_or_path.read()
        orig_name = filename or getattr(file_or_path, "filename", "") or "upload.xlsx"
        fname = orig_name.lower()
    else:
        p = Path(str(file_or_path))
        raw_bytes = p.read_bytes()
        orig_name = filename or p.name
        fname = orig_name.lower()

    if not raw_bytes:
        raise ValueError("Uploaded file is empty.")

    # 1. ZIP container -> .xlsx / .xlsm (even if saved with .xls extension)
    if raw_bytes.startswith(b"PK\x03\x04"):
        wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)

        def _looks_like_header(row):
            return sum(1 for c in row
                       if _match_header_key(str(c or "").strip().lower()) is not None) >= 2

        def _all_sheet_rows():
            # Read EVERY sheet in natural order so workbooks that spread offers
            # across tabs (e.g. one per month) are fully imported. The first
            # non-empty sheet supplies the header row. A later sheet is included
            # only when it begins with its own header row (its repeated header is
            # then dropped); sheets that do not start with a header - notes,
            # summaries, instructions - are skipped rather than imported as junk.
            seen_data = False
            for ws in wb.worksheets:
                non_empty = (r for r in ws.iter_rows(values_only=True)
                             if r and any(_clean_cell(c) is not None for c in r))
                try:
                    first = next(non_empty)
                except StopIteration:
                    continue  # empty sheet
                if not seen_data:
                    seen_data = True
                    yield first            # header detected downstream
                    for r in non_empty:
                        yield r
                elif _looks_like_header(first):
                    for r in non_empty:    # drop repeated header, keep the data
                        yield r

        gen = _all_sheet_rows()
        try:
            first = next(gen)
        except StopIteration:
            wb.close()
            raise ValueError("Workbook contains no data.")

        def _chain_rows(head=first, tail=gen):
            yield head
            for r in tail:
                yield r
        return _chain_rows(), wb.close, raw_bytes, orig_name

    # 2. Legacy OLE2 binary .xls
    if raw_bytes.startswith(b"\xd0\xcf\x11\xe0"):
        raise ValueError(
            "Legacy binary .xls format is not supported directly. "
            "Please save the file as .xlsx (Excel Workbook) or .csv and upload again."
        )

    head_lower = raw_bytes[:512].lstrip().lower()

    # 3. XML SpreadsheetML (.xls) - check before HTML because SpreadsheetML contains <Table>
    if head_lower.startswith(b"<?xml") or b"<workbook" in head_lower:
        try:
            return iter(_parse_spreadsheetml_rows(raw_bytes)), (lambda: None), raw_bytes, orig_name
        except ET.ParseError as exc:
            raise ValueError(f"Invalid XML spreadsheet file: {exc}")

    # 4. HTML table exported as .xls
    if b"<html" in head_lower or b"<!doctype" in head_lower or b"<table" in head_lower:
        text = raw_bytes.decode("utf-8-sig", errors="replace")
        parser = _HTMLTableParser()
        parser.feed(text)
        return iter(parser.rows), (lambda: None), raw_bytes, orig_name

    # 5. CSV (or .csv extension)
    if fname.endswith(".csv") or b"," in raw_bytes[:2048]:
        for enc in ("utf-8-sig", "cp1252", "latin-1"):
            try:
                text = raw_bytes.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            text = raw_bytes.decode("utf-8", errors="replace")
        reader = csv.reader(io.StringIO(text))
        return reader, (lambda: None), raw_bytes, orig_name

    raise ValueError("Unsupported or corrupted Excel file. Please upload a valid .xlsx, .xlsm, or .csv file.")


def _resolve_customer_cached(cust_name, cust_address, region, current_user_id, cust_cache, name_is_dummy=False):
    """Fast cached customer + contact resolution to avoid duplicate contacts on bulk/re-uploads.

    The customer address and the whole contact person are always fabricated here
    (the offers Excel format carries no address or contact columns), so those
    fields are recorded in dummy_fields and shown in purple until a user edits them.
    """
    key = cust_name.lower()
    if key in cust_cache:
        cid, contact_id = cust_cache[key]
        return cid, contact_id

    ts = now_iso()
    cust_dummy = ["address"] + (["name"] if name_is_dummy else [])
    cur = db.execute(
        "INSERT INTO customers (name, address, region, dummy_fields, created_at, created_by, updated_at, updated_by) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (cust_name, cust_address, region, ",".join(cust_dummy), ts, current_user_id, ts, current_user_id)
    )
    cid = cur.lastrowid

    clean_company = re.sub(r"[^a-zA-Z0-9]", "", cust_name).lower()[:12] or "company"
    contact_person = random.choice(DUMMY_NAMES)
    designation = random.choice(DUMMY_DESIGNATIONS)
    mobile = f"98{random.randint(10000000, 99999999)}"
    cust_email = f"procurement@{clean_company}.com"

    ccur = db.execute(
        "INSERT INTO customers_contacts (customers_id, person_name, designation, mobile, landline, email, dummy_fields) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (cid, contact_person, designation, mobile, "", cust_email, "person_name,designation,mobile,email")
    )
    contact_id = ccur.lastrowid
    cust_cache[key] = (cid, contact_id)
    return cid, contact_id


def _save_uploaded_excel_bytes(raw_bytes, orig_filename):
    """Store the uploaded Excel/CSV file under UPLOAD_DIR/excel_uploads/ and return relative path."""
    folder = Path(current_app.config["UPLOAD_DIR"]) / "excel_uploads"
    folder.mkdir(parents=True, exist_ok=True)
    safe = secure_filename(orig_filename or "") or "upload.xlsx"
    stored_name = f"{uuid.uuid4().hex[:10]}_{safe}"
    (folder / stored_name).write_bytes(raw_bytes)
    return f"excel_uploads/{stored_name}"


def list_excel_uploads():
    """Return uploaded Excel sheets newest-first with uploader name and active linked offer count."""
    return db.q(
        "SELECT e.id, e.filename, e.stored_path, e.uploaded_by, e.uploaded_at, "
        "e.total_rows, e.created_offers, e.updated_offers, "
        "COALESCE(u.full_name, 'Admin') AS uploaded_by_name, "
        "(SELECT COUNT(*) FROM excel_upload_offers eo "
        " JOIN offers o ON o.id = eo.offer_id WHERE eo.upload_id = e.id) AS active_offers "
        "FROM excel_uploads e "
        "LEFT JOIN users u ON u.id = e.uploaded_by "
        "ORDER BY e.id DESC"
    )


def get_excel_upload(upload_id):
    return db.q1("SELECT * FROM excel_uploads WHERE id = ?", (upload_id,))


def delete_excel_upload(upload_id):
    """
    Delete an uploaded Excel sheet record, its stored file, and all offers imported from it
    so that its data is completely removed from the CRM and dashboard.
    Returns dict(filename, deleted_offers) or None if not found.
    """
    row = get_excel_upload(upload_id)
    if not row:
        return None

    offer_rows = db.q("SELECT offer_id FROM excel_upload_offers WHERE upload_id = ?", (upload_id,))
    offer_ids = [r["offer_id"] for r in offer_rows]

    affected_bases = set()
    deleted_offers = 0

    for i in range(0, len(offer_ids), 500):
        chunk = offer_ids[i:i + 500]
        ph = ",".join("?" * len(chunk))
        for r in db.q(f"SELECT id, base_no FROM offers WHERE id IN ({ph})", chunk):
            if r.get("base_no"):
                affected_bases.add(r["base_no"])
        db.execute(f"DELETE FROM followups WHERE offer_id IN ({ph})", chunk)
        db.execute(f"DELETE FROM comments WHERE entity='offers' AND entity_id IN ({ph})", chunk)
        cur = db.execute(f"DELETE FROM offers WHERE id IN ({ph})", chunk)
        deleted_offers += cur.rowcount or 0
        db.execute(f"DELETE FROM excel_upload_offers WHERE offer_id IN ({ph})", chunk)

    # Restore is_latest=1 on the newest remaining revision for any affected base_no
    for base_no in affected_bases:
        has_latest = db.q1("SELECT id FROM offers WHERE base_no=? AND is_latest=1 LIMIT 1", (base_no,))
        if not has_latest:
            newest = db.q1("SELECT id FROM offers WHERE base_no=? ORDER BY id DESC LIMIT 1", (base_no,))
            if newest:
                db.execute("UPDATE offers SET is_latest=1 WHERE id=?", (newest["id"],))

    db.execute("DELETE FROM excel_upload_offers WHERE upload_id = ?", (upload_id,))
    db.execute("DELETE FROM excel_uploads WHERE id = ?", (upload_id,))
    db.get_db().commit()

    # Remove stored file from disk if present
    try:
        p = uploads.abs_path(row["stored_path"])
        if p.exists():
            p.unlink()
    except Exception:
        pass

    return {"filename": row["filename"], "deleted_offers": deleted_offers}


def import_excel_offers(file_or_path, current_user_id=1, filename=None, record_upload=True):
    """
    Imports or updates offers from an Excel / CSV file.
    Returns a dict with statistics and details of the operation.
    """
    close_fn = lambda: None
    try:
        raw_rows, close_fn, raw_bytes, orig_name = _read_tabular_rows(file_or_path, filename=filename)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"Could not read file: {e}"}

    try:
        header_row, rows_iter = _find_header_and_rows(raw_rows)
        if not header_row:
            return {"ok": False, "error": "Empty workbook"}

        mapping = map_columns(header_row)
        dummy_pdf = ensure_dummy_offer_pdf()

        # Preload caches for O(1) lookups during bulk uploads and duplicate detection
        u_rows = db.q("SELECT id, full_name, email FROM users")
        user_cache = {
            "by_name": {" ".join((r["full_name"] or "").split()).lower(): r for r in u_rows if r.get("full_name")},
            "by_email": {(r["email"] or "").strip().lower(): r for r in u_rows if r.get("email")},
        }

        c_rows = db.q(
            "SELECT c.id, c.name, "
            "(SELECT k.id FROM customers_contacts k WHERE k.customers_id = c.id ORDER BY k.id LIMIT 1) AS contact_id "
            "FROM customers c"
        )
        cust_cache = {}
        for r in c_rows:
            cname = " ".join((r["name"] or "").split()).lower()
            if cname:
                contact_id = r["contact_id"]
                if not contact_id:
                    clean_company = re.sub(r"[^a-zA-Z0-9]", "", cname)[:12] or "company"
                    ccur = db.execute(
                        "INSERT INTO customers_contacts (customers_id, person_name, designation, mobile, landline, email, dummy_fields) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (r["id"], random.choice(DUMMY_NAMES), random.choice(DUMMY_DESIGNATIONS),
                         f"98{random.randint(10000000, 99999999)}", "", f"procurement@{clean_company}.com",
                         "person_name,designation,mobile,email")
                    )
                    contact_id = ccur.lastrowid
                cust_cache[cname] = (r["id"], contact_id)

        o_rows = db.q("SELECT id, offer_no, base_no, enquiry_no, next_followup_date, dummy_fields FROM offers")
        offer_cache = {}
        for r in o_rows:
            if r.get("offer_no"):
                offer_cache[str(r["offer_no"]).strip().lower()] = r

        pw_hash = hash_password("12345678")

        stats = {
            "total_rows": 0,
            "created_offers": 0,
            "updated_offers": 0,
            "created_users": [],
            "customers_touched": set(),
            "skipped_rows": 0,
            "errors": [],
        }
        touched_offer_ids = []

        auto_seq = 1
        for row_idx, row in enumerate(rows_iter, start=2):
            if not row or all(_clean_cell(cell) is None for cell in row):
                stats["skipped_rows"] += 1
                continue

            def get_val(key):
                idx = mapping.get(key)
                if idx is not None and idx < len(row):
                    return _clean_cell(row[idx])
                return None

            dummy = []   # field names auto-filled for this offer -> shown purple

            # 1. Offer number
            raw_offer = get_val("offer")
            if raw_offer is None:
                dummy.append("offer_no")
                while True:
                    candidate = f"OFF-{10000 + auto_seq}"
                    auto_seq += 1
                    if candidate.lower() not in offer_cache:
                        offer_no = candidate
                        break
            else:
                if isinstance(raw_offer, float) and raw_offer.is_integer():
                    offer_no = str(int(raw_offer))
                else:
                    offer_no = str(raw_offer).strip()
                    if offer_no.endswith(".0") and offer_no[:-2].isdigit():
                        offer_no = offer_no[:-2]

            base_no, revision = split_offer_no(offer_no)
            if not base_no:
                base_no = offer_no
                revision = ""

            # 2. Region
            region = normalize_region(get_val("region"))

            # 3. Customer & Contact (cached)
            raw_cust = get_val("customer")
            if raw_cust is not None:
                cust_name = " ".join(str(raw_cust).split())
            else:
                cust_name = f"Customer {random.randint(100, 999)} Pvt Ltd"
            cust_address = f"Plot No. {random.randint(10, 500)}, Industrial Estate, Phase {random.randint(1, 4)}, {region}"
            customer_id, contact_id = _resolve_customer_cached(
                cust_name, cust_address, region, current_user_id, cust_cache,
                name_is_dummy=(raw_cust is None))
            stats["customers_touched"].add(cust_name.lower())

            # 4. Dates
            raw_offer_date = get_val("offer_sent_on")
            raw_enq_date = get_val("enq_received")
            offer_date = parse_excel_date(raw_offer_date)
            enquiry_date = parse_excel_date(raw_enq_date)
            if offer_date is None:
                dummy.append("offer_date")
            if enquiry_date is None:
                dummy.append("enquiry_date")

            if not offer_date and not enquiry_date:
                offer_date = today_iso()
                enquiry_date = (date.today() - timedelta(days=random.randint(1, 5))).isoformat()
            elif not offer_date:
                offer_date = enquiry_date
            elif not enquiry_date:
                try:
                    enquiry_date = (datetime.strptime(offer_date, "%Y-%m-%d").date() - timedelta(days=random.randint(1, 4))).isoformat()
                except Exception:
                    enquiry_date = offer_date

            if offer_date < enquiry_date:
                offer_date = enquiry_date

            # 5. Enquiry details
            enquiry_mode = normalize_enquiry_mode(get_val("enquiry_type"))
            raw_enq_no = get_val("enquiry_no")

            # 6. Scope & Price
            item_type = normalize_item_type(get_val("item"))
            moc = normalize_moc(get_val("moc"))
            raw_nos = get_val("nos")
            raw_price = get_val("offered_price")
            quantity = parse_excel_quantity(raw_nos)
            quoted_value = parse_excel_money(raw_price)
            if raw_nos is None or str(raw_nos).strip() == "":
                dummy.append("quantity")
            if raw_price is None or str(raw_price).strip() == "" or str(raw_price).strip().lower() == "technical":
                dummy.append("quoted_value")
            raw_curr = get_val("currency")
            currency = str(raw_curr or "INR").strip().upper()
            if currency not in C.CURRENCIES:
                currency = "INR"
            if not raw_curr or str(raw_curr).strip().upper() not in C.CURRENCIES:
                dummy.append("currency")

            # 7. Rating & Status
            raw_rating = get_val("rating")
            rating = normalize_rating(raw_rating)
            status = normalize_status(get_val("status"), raw_rating)

            # 8. Person / Marketing Engineer (cached)
            raw_person = get_val("person")
            eng_id, created_user, u_email, u_name = find_or_create_marketing_user(
                raw_person, region, _cache=user_cache, _pw_hash=pw_hash
            )
            if created_user and not any(u["email"] == u_email for u in stats["created_users"]):
                stats["created_users"].append({"name": u_name, "email": u_email, "role": "marketing"})

            ts = now_iso()
            offer_key = offer_no.lower()
            existing = offer_cache.get(offer_key)

            if not raw_enq_no:
                dummy.append("enquiry_no")

            if existing:
                enquiry_no = str(raw_enq_no).strip() if raw_enq_no else (existing.get("enquiry_no") or f"RFQ-{random.randint(1000, 9999)}")
                # Preserve any marks on fields this update does not write (offer_pdf,
                # next_followup_date), drop the ones for columns being refreshed, then
                # add the freshly-detected ones for this row.
                prev = [x for x in (existing.get("dummy_fields") or "").split(",") if x]
                written = {"offer_no", "offer_date", "enquiry_date", "quantity", "quoted_value", "currency", "enquiry_no"}
                merged = [x for x in prev if x not in written] + dummy
                dummy_fields = ",".join(dict.fromkeys(merged))
                db.execute(
                    "UPDATE offers SET customer_id=?, contact_id=?, offer_date=?, region=?, enquiry_no=?, "
                    "enquiry_date=?, enquiry_mode=?, item_type=?, moc=?, quantity=?, quoted_value=?, currency=?, "
                    "assigned_engineer_id=?, rating=?, status=?, dummy_fields=?, updated_at=?, updated_by=? WHERE id=?",
                    (
                        customer_id, contact_id, offer_date, region, enquiry_no,
                        enquiry_date, enquiry_mode, item_type, moc, quantity, quoted_value, currency,
                        eng_id, rating, status, dummy_fields, ts, current_user_id, existing["id"]
                    )
                )
                existing["enquiry_no"] = enquiry_no
                existing["dummy_fields"] = dummy_fields
                touched_offer_ids.append(existing["id"])
                stats["updated_offers"] += 1
            else:
                enquiry_no = str(raw_enq_no).strip() if raw_enq_no else f"RFQ-{random.randint(1000, 9999)}"
                next_followup = (date.today() + timedelta(days=random.randint(7, 21))).isoformat()
                # next_followup_date and the placeholder offer_pdf are always fabricated
                dummy_fields = ",".join(dict.fromkeys(dummy + ["next_followup_date", "offer_pdf"]))
                cur = db.execute(
                    "INSERT INTO offers (customer_id, contact_id, offer_no, base_no, revision, offer_date, region, "
                    "enquiry_no, enquiry_date, enquiry_mode, item_type, moc, quantity, quoted_value, currency, "
                    "offer_pdf, assigned_engineer_id, rating, status, next_followup_date, dummy_fields, is_latest, "
                    "created_at, created_by, updated_at, updated_by) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)",
                    (
                        customer_id, contact_id, offer_no, base_no, revision, offer_date, region,
                        enquiry_no, enquiry_date, enquiry_mode, item_type, moc, quantity, quoted_value, currency,
                        dummy_pdf, eng_id, rating, status, next_followup, dummy_fields, ts, current_user_id, ts, current_user_id
                    )
                )
                new_id = cur.lastrowid
                db.execute("UPDATE offers SET is_latest=0 WHERE base_no=? AND id != ?", (base_no, new_id))
                offer_cache[offer_key] = {
                    "id": new_id,
                    "offer_no": offer_no,
                    "base_no": base_no,
                    "enquiry_no": enquiry_no,
                    "next_followup_date": next_followup,
                    "dummy_fields": dummy_fields,
                }
                touched_offer_ids.append(new_id)
                stats["created_offers"] += 1

            stats["total_rows"] += 1

        if record_upload and stats["total_rows"] > 0:
            stored_rel = _save_uploaded_excel_bytes(raw_bytes, orig_name)
            ucur = db.execute(
                "INSERT INTO excel_uploads (filename, stored_path, uploaded_by, uploaded_at, total_rows, created_offers, updated_offers) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (orig_name, stored_rel, current_user_id, now_iso(),
                 stats["total_rows"], stats["created_offers"], stats["updated_offers"])
            )
            upload_id = ucur.lastrowid
            unique_oids = list(dict.fromkeys(touched_offer_ids))
            db.get_db().executemany(
                "INSERT OR IGNORE INTO excel_upload_offers (upload_id, offer_id) VALUES (?, ?)",
                [(upload_id, oid) for oid in unique_oids]
            )
            stats["upload_id"] = upload_id

        db.get_db().commit()
        stats["customers_count"] = len(stats["customers_touched"])
        del stats["customers_touched"]
        stats["ok"] = True
        return stats
    except Exception as exc:
        try:
            db.get_db().rollback()
        except Exception:
            pass
        return {"ok": False, "error": f"Import failed: {exc}"}
    finally:
        try:
            close_fn()
        except Exception:
            pass


def generate_sample_excel_template():
    """
    Generates a sample Excel workbook (.xlsx) matching the structure shown in the user's reference image.
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Offers"

    headers = [
        "Offer", "Customer", "Enquiry Type", "Region", "Enq Received",
        "Offer Sent on", "Item", "Nos", "Offered Price", "Currency",
        "Rating", "MOC", "Person", "Status", "Month"
    ]
    ws.append(headers)

    sample_rows = [
        ["1024", "Doshion Environment and Water Solutions", "E-Mail", "Gujarat", "30-09-2026", "01-10-2026", "Pump", "Multiple", 3163878.00, "INR", "D", "M", "Kiran Sharma", "LIVE", "2026-10"],
        ["1025", "Bokaro Steel Plant", "E-Mail", "North East", "01-10-2026", "01-10-2026", "Pump", 2, 620000.00, "INR", "D", "M", "Dinesh Kumar", "LIVE", "2026-10"],
        ["1026", "KRBL Ltd", "E-Mail", "North India", "30-09-2026", "01-10-2026", "Spare", "Multiple", 83109.00, "INR", "B", "M/NM", "Vikas Shukla", "LIVE", "2026-10"],
        ["1027", "Premier Synthochem Industries", "E-Mail", "Maharashtra", "01-10-2026", "01-10-2026", "Spare", "Multiple", 328812.00, "INR", "20976", "M", "Sourabh Patil", "LIVE", "2026-10"],
        ["1028", "Anthem BioScience", "Verbal", "Karnataka", "01-10-2026", "01-10-2026", "Spare", 1, 4500.00, "INR", "20978", "M", "Jashwanth C", "LIVE", "2026-10"],
        ["1029", "Sail Rourkela", "Tender", "North East", "26-09-2026", "01-10-2026", "Pump", 1, 1250000.00, "INR", "B", "M", "Dinesh Kumar", "LIVE", "2026-10"],
        ["1030", "Hindustan Zinc Limited", "E-Mail", "Rajasthan", "01-10-2026", "01-10-2026", "Pump", 3, 2025000.00, "INR", "B", "NM", "Vikas Shukla", "LIVE", "2026-10"],
        ["1031", "Panchmukhi Pharma Chem", "Verbal", "Karnataka", "03-10-2026", "03-10-2026", "Pump", "Multiple", 104776.00, "INR", "20982", "M", "Jashwanth C", "LIVE", "2026-10"],
        ["1032", "Testmacs Industries Pvt Ltd", "E-Mail", "North East", "01-10-2026", "03-10-2026", "Pump", 1, 4122000.00, "INR", "B", "M", "Dinesh Kumar", "LIVE", "2026-10"],
        ["1033", "DAE STORES UNIT", "Tender", "Tamil Nadu", "15-09-2026", "05-10-2026", "Pump", 4, 780000.00, "INR", "B", "NM", "Dinesh Kumar", "LIVE", "2026-10"],
        ["1036", "The Phosphate Company Ltd", "E-Mail", "North East", "04-10-2026", "05-10-2026", "Spare", "Multiple", 227049.00, "INR", "OA", "NM", "Dinesh Kumar", "Order Acquired", "2026-10"],
        ["1037", "Beekay Engineering Corporation", "E-Mail", "North India", "05-10-2026", "05-10-2026", "Pump", "Multiple", 825788.00, "INR", "B", "M", "Vikas Shukla", "LIVE", "2026-10"],
        ["1039", "National Fertilizers Limited", "E-Mail", "Madhya Pradesh", "03-10-2026", "05-10-2026", "Spare", "Multiple", 271670.00, "INR", "D", "M", "Vikas Shukla", "LIVE", "2026-10"],
        ["1040", "VRL Automation Engineering", "E-Mail", "Karnataka", "05-10-2026", "06-10-2026", "Pump", "Multiple", "Technical", "INR", "D", "M", "Jashwanth C", "LIVE", "2026-10"],
        ["1041", "Bioneu Life Sciences Pvt Ltd", "E-Mail", "Andhra Pradesh", "05-10-2026", "06-10-2026", "Pump", 5, 4102425.00, "INR", "B", "M", "Dinesh Kumar", "LIVE", "2026-10"],
        ["1046", "Alufluoride LTD", "E-Mail", "Andhra Pradesh", "07-10-2026", "07-10-2026", "Pump+Spares", "Multiple", 4723093.00, "INR", "OA", "M", "Dinesh Kumar", "Order Acquired", "2026-10"],
        ["1057", "Hamon Cooling Systems Pvt Ltd.", "Spares", "Maharashtra", "08-10-2026", "09-10-2026", "Spare", "Multiple", 173368.00, "INR", "B", "M", "Sourabh Patil", "LIVE", "2026-10"]
    ]

    for r in sample_rows:
        ws.append(r)

    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1F3A5F", end_color="1F3A5F", fill_type="solid")
    for cell in ws[1]:
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for col in ws.columns:
        col_letter = get_column_letter(col[0].column)
        max_len = max(len(str(c.value or "")) for c in col)
        ws.column_dimensions[col_letter].width = max(max_len + 4, 12)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.getvalue()
