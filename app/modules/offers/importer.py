"""
importer.py - Excel / CSV importer for Offers and Marketing Engineers.
Handles Excel uploads (.xlsx, .xlsm, HTML/XML .xls, .csv) conforming to the Process Pumps CRM format.
Auto-creates marketing engineers if they don't exist:
  email: 'name'@gmail.com
  password: '12345678'
Never invents data: blank or unrecognised cells stay blank in the CRM and are reported
back to the user, as are rows that could not be imported (total rows, reused offer numbers).
Preserves 'Multiple' quantities and supports idempotent re-uploads (upsert by offer_no).
"""
import csv
import difflib
import io
import json
import re
import uuid
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

import openpyxl
from flask import current_app
from werkzeug.utils import secure_filename

from app import choices as C
from app.core import db, uploads
from app.core.auth import hash_password
from app.core.util import now_iso, parse_date, split_offer_no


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

DEFAULT_CURRENCY = "INR"     # used when the currency cell is blank (marked purple)
DEFAULT_STATUS = "LIVE"

# Contact names older imports made up, always with a procurement@<company>.com address.
# The earliest ones were not marked in dummy_fields, so they are recognised by this pair.
OLD_INVENTED_CONTACTS = ("Rajesh Patel", "Amit Verma", "Suresh Kumar", "Sunil Joshi", "Praveen Rao", "V. K. Mehta")

# field -> label used in the import report
FIELD_LABELS = {
    "offer_date": "Offer date", "enquiry_date": "Enquiry date", "region": "Region",
    "enquiry_mode": "Enquiry mode", "item_type": "Item", "moc": "MOC", "quantity": "Quantity",
    "quoted_value": "Price", "currency": "Currency", "rating": "Rating", "status": "Status",
    "assigned_engineer_id": "Person",
}


class _Row(list):
    """A spreadsheet row that remembers where it came from, e.g. "February, row 37"."""
    where = ""
    sheet = ""

    @classmethod
    def at(cls, cells, where, sheet=""):
        row = cls(cells)
        row.where, row.sheet = where, sheet
        return row


_MONTH_TITLE = re.compile(r"^\W*(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\W*(\d{4}|\d{2})?\W*$", re.I)


def _sheet_months(rows, date_col):
    """{sheet title: "2026-01"} for sheets named after a month ("January", "Jan-26").
    Without a year in the title, the most common offer-date year on that sheet is used."""
    years = {}
    for row in rows:
        d = parse_excel_date(row[date_col]) if date_col is not None and date_col < len(row) else None
        years.setdefault(row.sheet, Counter()).update([d[:4]] if d else [])
    out = {}
    for sheet, count in years.items():
        m = _MONTH_TITLE.match(sheet or "")
        if not m:
            continue
        year = m.group(2) or (count.most_common(1)[0][0] if count else None)
        if year:
            month = "jan feb mar apr may jun jul aug sep oct nov dec".split().index(m.group(1).lower()) + 1
            out[sheet] = "%04d-%02d" % (int(year) + (2000 if len(year) == 2 else 0), month)
    return out


def _as_written(val):
    """A register cell in a form that can be stored as JSON."""
    if isinstance(val, (datetime, date)):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, float) and val.is_integer():
        return int(val)
    return val if val is None or isinstance(val, (int, float)) else " ".join(str(val).split())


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


# Each normalizer returns the CRM value, or None when the cell is blank or not recognised.
def normalize_region(val):
    val = _clean_cell(val)
    if not val:
        return None
    s = " ".join(str(val).split()).lower()
    for syn, canonical in REGION_SYNONYMS.items():
        if syn in s:
            return canonical
    # Spelling slips such as "Andha Pradesh" or "Noth East"
    close = difflib.get_close_matches(s, REGION_SYNONYMS, n=1, cutoff=0.92)
    return REGION_SYNONYMS[close[0]] if close else None


def normalize_moc(val):
    val = _clean_cell(val)
    if not val:
        return None
    s = str(val).strip().upper()
    if s in ("M", "METALLIC", "METALLIC ONLY"):
        return "Metallic only"
    if s in ("NM", "NON-METALLIC", "NON METALLIC", "NON-METALLIC ONLY"):
        return "Non-Metallic only"
    if "M/NM" in s or "NM/M" in s or "BOTH" in s:
        return "Both Metallic and Non-Metallic"
    return None


def normalize_item_type(val):
    val = _clean_cell(val)
    if not val:
        return None
    s = str(val).strip().lower()
    if "both" in s or ("pump" in s and "spare" in s):
        return "Both"
    if "pump" in s:
        return "Pump"
    if "spare" in s:
        return "Spare"
    return None


def normalize_enquiry_mode(val):
    val = _clean_cell(val)
    if not val:
        return None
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
    return None


def normalize_rating(val):
    val = _clean_cell(val)
    if not val:
        return None
    s = str(val).strip().upper()
    if s in C.RATINGS:
        return s
    if s == "OA":
        return "A"
    return None


def normalize_status(val, rating=None):
    rating_c = _clean_cell(rating)
    if rating_c and str(rating_c).strip().upper() == "OA":
        return "Order Acquired"
    val = _clean_cell(val)
    if not val:
        return None
    s = str(val).strip()
    if s.upper() in ("OA", "ORDER ACQUIRED"):
        return "Order Acquired"
    if s.upper() in ("OPEN", "LIVE"):
        return "LIVE"
    for st in C.OFFER_STATUSES:
        if st.lower() == s.lower():
            return st
    return None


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


def _is_technical(val):
    """'Technical' in the price / rating column = technical offer, no price quoted yet."""
    return str(val or "").strip().lower() == "technical"


def parse_excel_money(val):
    val = _clean_cell(val)
    if val is None:
        return None
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        s = re.sub(r"(?:INR|Rs\.?|USD|EUR|GBP|AED|₹|\$|€|£|/-)", "", str(val), flags=re.IGNORECASE)
        try:
            val = float(s.replace(",", "").strip())
        except ValueError:
            return None
    return round(float(val), 2) if 0 <= val < float("inf") else None


def parse_excel_quantity(val):
    val = _clean_cell(val)
    if val is None:
        return None
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        s = str(val).strip().lower()
        if s in ("mult", "many", "all", "various") or difflib.get_close_matches(s, ["multiple"], cutoff=0.85):
            return "Multiple"
        try:
            val = float(s.replace(",", ""))
        except ValueError:
            return None
    return int(val) if 1 <= val < float("inf") else None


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
    if not cleaned or not re.search(r"[^\W_]", str(cleaned)):
        return None, False, None, None      # nobody named -> leave the offer unassigned

    name = " ".join(str(cleaned).split())
    name_key = name.lower()
    if name_key in _cache["by_name"]:
        u = _cache["by_name"][name_key]
        return u["id"], False, u["email"], u["full_name"]

    clean_slug = re.sub(r"[^a-zA-Z0-9]", "", name).lower() or f"engineer{len(_cache['by_email']) + 1}"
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
    reg_val = region or ""

    cur = db.execute(
        "INSERT INTO users (full_name, email, role, phone, regions, active, password_hash, created_at, updated_at) "
        "VALUES (?, ?, 'marketing', NULL, ?, 1, ?, ?, ?)",
        (name, candidate_email, reg_val, pw_hash, now, now)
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
            buffer.append(r)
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
                non_empty = (_Row.at(r, f"{ws.title}, row {n}", ws.title)
                             for n, r in enumerate(ws.iter_rows(values_only=True), start=1)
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


def _resolve_customer_cached(cust_name, region, current_user_id, cust_cache):
    """Find-or-create the customer by name. Returns (customer_id, contact_id or None).

    The register has no address or contact columns, so those stay empty until a user adds them."""
    key = cust_name.lower()
    if key not in cust_cache:
        ts = now_iso()
        cur = db.execute(
            "INSERT INTO customers (name, region, created_at, created_by, updated_at, updated_by) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (cust_name, region, ts, current_user_id, ts, current_user_id)
        )
        cust_cache[key] = (cur.lastrowid, None)
    return cust_cache[key]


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


def import_excel_offers(file_or_path, current_user_id=1, filename=None, record_upload=True, only_register_data=False):
    """
    Imports or updates offers from an Excel / CSV file.
    only_register_data: change nothing except offers.register_data (the register's own
    wording, used by the Excel download) of offers that already exist.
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
        header_row, rows_iter = _find_header_and_rows(
            r if isinstance(r, _Row) else _Row.at(r, f"row {n}") for n, r in enumerate(raw_rows, start=1))
        if not header_row:
            return {"ok": False, "error": "Empty workbook"}

        mapping = map_columns(header_row)
        rows = list(rows_iter)      # finish the slow file read before locking the database
        sheet_months = _sheet_months(rows, mapping.get("offer_sent_on"))
        pw_hash = hash_password("12345678")

        # Take the write lock BEFORE looking up existing offers. Two uploads running at the
        # same time then queue up, and the second one updates instead of creating duplicates.
        conn = db.get_db()
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")

        # Preload caches for O(1) lookups during bulk uploads and duplicate detection
        u_rows = db.q("SELECT id, full_name, email FROM users")
        user_cache = {
            "by_name": {" ".join((r["full_name"] or "").split()).lower(): r for r in u_rows if r.get("full_name")},
            "by_email": {(r["email"] or "").strip().lower(): r for r in u_rows if r.get("email")},
        }

        # Contacts invented by an older import are not used for offers.
        c_rows = db.q(
            "SELECT c.id, c.name, (SELECT k.id FROM customers_contacts k WHERE k.customers_id = c.id "
            "AND ',' || COALESCE(k.dummy_fields, '') || ',' NOT LIKE '%%,person_name,%%' "
            "AND NOT (k.person_name IN (%s) AND COALESCE(k.email, '') LIKE 'procurement@%%') "
            "ORDER BY k.id LIMIT 1) AS contact_id FROM customers c" % ",".join("?" * len(OLD_INVENTED_CONTACTS)),
            OLD_INVENTED_CONTACTS
        )
        cust_cache = {}
        for r in c_rows:
            cname = " ".join((r["name"] or "").split()).lower()
            if cname:
                cust_cache[cname] = (r["id"], r["contact_id"])

        offer_cache = {}
        for r in db.q("SELECT * FROM offers ORDER BY is_latest, id"):
            if r.get("offer_no"):
                offer_cache[str(r["offer_no"]).strip().lower()] = r

        stats = {
            "total_rows": 0,
            "created_offers": 0,
            "updated_offers": 0,
            "created_users": [],
            "customers_touched": set(),
            "skipped_rows": 0,
            "not_imported": [],        # rows left out: where / offer_no / customer / reason
            "warnings": [],            # imported, but something needs checking: where / offer_no / customer / issues
            "blank_fields": Counter(), # field label -> imported rows where it was left blank
            "errors": [],
        }
        touched_offer_ids = []
        seen_in_file = {}              # offer no -> (customer key, where)

        for row in rows:
            if all(_clean_cell(cell) is None for cell in row):
                stats["skipped_rows"] += 1
                continue

            def get_val(key):
                idx = mapping.get(key)
                if idx is not None and idx < len(row):
                    return _clean_cell(row[idx])
                return None

            # 1. Offer number & customer: without both it is not an offer
            raw_offer, raw_cust = get_val("offer"), get_val("customer")
            offer_no = "" if raw_offer is None else str(raw_offer).strip()
            if offer_no.endswith(".0") and offer_no[:-2].isdigit():
                offer_no = offer_no[:-2]
            cust_name = " ".join(str(raw_cust or "").split())

            def leave_out(reason):
                stats["not_imported"].append(
                    {"where": row.where, "offer_no": offer_no, "customer": cust_name, "reason": reason})

            if not offer_no and not cust_name:
                leave_out("No offer number or customer - looks like a total row")
                continue
            if not offer_no:
                leave_out("Offer number is missing")
                continue
            if not cust_name:
                leave_out("Customer is missing")
                continue

            issues = []
            offer_key, cust_key = offer_no.lower(), cust_name.lower()
            if offer_key in seen_in_file:
                first_cust, first_where = seen_in_file[offer_key]
                if first_cust != cust_key:
                    leave_out(f"Offer number already used for another customer at {first_where}")
                    continue
                issues.append(f"Offer number repeated (also at {first_where}); this later row updated it")
            seen_in_file.setdefault(offer_key, (cust_key, row.where))

            base_no, revision = split_offer_no(offer_no)
            if not base_no:
                base_no, revision = offer_no, ""

            # 2. Convert the cells. None = blank or not recognised, never a guess.
            raw = {
                "region": get_val("region"), "offer_date": get_val("offer_sent_on"),
                "enquiry_date": get_val("enq_received"), "enquiry_mode": get_val("enquiry_type"),
                "item_type": get_val("item"), "moc": get_val("moc"), "quantity": get_val("nos"),
                "quoted_value": get_val("offered_price"), "currency": get_val("currency"),
                "rating": get_val("rating"), "status": get_val("status"),
            }
            currency = str(raw["currency"] or "").strip().upper()
            vals = {
                "region": normalize_region(raw["region"]),
                "offer_date": parse_excel_date(raw["offer_date"]),
                "enquiry_date": parse_excel_date(raw["enquiry_date"]),
                "enquiry_mode": normalize_enquiry_mode(raw["enquiry_mode"]),
                "item_type": normalize_item_type(raw["item_type"]),
                "moc": normalize_moc(raw["moc"]),
                "quantity": parse_excel_quantity(raw["quantity"]),
                "quoted_value": parse_excel_money(raw["quoted_value"]),
                "currency": currency if currency in C.CURRENCIES else None,
                "rating": normalize_rating(raw["rating"]),
                "status": normalize_status(raw["status"], raw["rating"]),
            }
            for f, v in raw.items():
                if v is None or vals[f] is not None or (f in ("quoted_value", "rating") and _is_technical(v)):
                    continue
                issues.append(f"{FIELD_LABELS[f]} not recognised: {v}")
            if vals["offer_date"] and vals["enquiry_date"] and vals["offer_date"] < vals["enquiry_date"]:
                issues.append("Offer date is before the enquiry date")

            # What the register says, next to what it was converted to. The Excel download
            # shows the register's wording for as long as the CRM value is still the converted one.
            as_written = {f: _as_written(v) for f, v in raw.items()}
            as_written.update(customer_id=cust_name, assigned_engineer_id=_as_written(get_val("person")),
                              month=_as_written(get_val("month")))
            converted = dict(vals, status=vals["status"] or DEFAULT_STATUS,
                             currency=vals["currency"] or DEFAULT_CURRENCY)

            if only_register_data:
                existing = offer_cache.get(offer_key)
                if existing:
                    eng = user_cache["by_name"].get(str(as_written["assigned_engineer_id"] or "").lower())
                    slug = re.sub(r"[^a-z0-9]", "", str(as_written["assigned_engineer_id"] or "").lower())
                    eng = eng or user_cache["by_email"].get(slug + "@gmail.com")
                    converted["assigned_engineer_id"] = eng["id"] if eng else None
                    db.execute("UPDATE offers SET register_data=? WHERE id=?", (json.dumps(
                        {"month": sheet_months.get(row.sheet), "written": as_written, "converted": converted},
                        ensure_ascii=False), existing["id"]))
                    stats["updated_offers"] += 1
                continue

            # 3. Customer & marketing engineer (cached)
            customer_id, contact_id = _resolve_customer_cached(
                cust_name, vals["region"], current_user_id, cust_cache)
            stats["customers_touched"].add(cust_key)
            eng_id, created_user, u_email, u_name = find_or_create_marketing_user(
                get_val("person"), vals["region"], _cache=user_cache, _pw_hash=pw_hash
            )
            if created_user:
                stats["created_users"].append({"name": u_name, "email": u_email, "role": "marketing"})
            vals["assigned_engineer_id"] = converted["assigned_engineer_id"] = eng_id
            raw_enq_no = get_val("enquiry_no")
            vals["enquiry_no"] = str(raw_enq_no).strip() if raw_enq_no is not None else None

            ts = now_iso()
            existing = offer_cache.get(offer_key)
            if existing:
                # A blank cell never wipes what is in the CRM - except values an older
                # import invented (listed in dummy_fields), which are cleared.
                invented = {x for x in (existing.get("dummy_fields") or "").split(",") if x}
                new = {f: v for f, v in vals.items() if v is not None or f in invented}
                for f in ("next_followup_date", "offer_pdf"):
                    if f in invented:
                        new[f] = None
                new["customer_id"] = customer_id
                if existing["customer_id"] != customer_id or not existing["contact_id"]:
                    new["contact_id"] = contact_id
            else:
                invented = set()
                new = dict(vals, customer_id=customer_id, contact_id=contact_id, offer_no=offer_no,
                           base_no=base_no, revision=revision, is_latest=1,
                           status=vals["status"] or DEFAULT_STATUS, created_at=ts, created_by=current_user_id)
            marks = invented - set(new)
            if "currency" in new and new["currency"] is None:
                new["currency"] = DEFAULT_CURRENCY
                marks.add("currency")
            new["register_data"] = json.dumps(
                {"month": sheet_months.get(row.sheet), "written": as_written, "converted": converted}, ensure_ascii=False)
            new.update(dummy_fields=",".join(sorted(marks)), updated_at=ts, updated_by=current_user_id)

            # Column names below come from this function, never from the file.
            if existing:
                db.execute("UPDATE offers SET %s WHERE id=?" % ", ".join(f"{k}=?" for k in new),
                           [*new.values(), existing["id"]])
                existing.update(new)
                saved = existing
                stats["updated_offers"] += 1
            else:
                cur = db.execute("INSERT INTO offers (%s) VALUES (%s)" % (", ".join(new), ", ".join("?" * len(new))),
                                 list(new.values()))
                saved = offer_cache[offer_key] = dict(new, id=cur.lastrowid)
                db.execute("UPDATE offers SET is_latest=0 WHERE base_no=? AND id != ?", (base_no, saved["id"]))
                stats["created_offers"] += 1
            touched_offer_ids.append(saved["id"])

            for f, label in FIELD_LABELS.items():
                if saved.get(f) in (None, ""):
                    stats["blank_fields"][label] += 1
            if issues:
                stats["warnings"].append(
                    {"where": row.where, "offer_no": offer_no, "customer": cust_name, "issues": issues})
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
        stats["blank_fields"] = dict(stats["blank_fields"].most_common())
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
        ["1024", "Example Customer 01 Pvt Ltd", "E-Mail", "Gujarat", "30-09-2026", "01-10-2026", "Pump", "Multiple", 50000.00, "INR", "D", "M", "Asha Nair", "LIVE", "2026-10"],
        ["1025", "Example Customer 02 Pvt Ltd", "E-Mail", "North East", "01-10-2026", "01-10-2026", "Pump", 2, 100000.00, "INR", "D", "M", "Rohan Das", "LIVE", "2026-10"],
        ["1026", "Example Customer 03 Pvt Ltd", "E-Mail", "North India", "30-09-2026", "01-10-2026", "Spare", "Multiple", 150000.00, "INR", "B", "M/NM", "Meera Joshi", "LIVE", "2026-10"],
        ["1027", "Example Customer 04 Pvt Ltd", "E-Mail", "Maharashtra", "01-10-2026", "01-10-2026", "Spare", "Multiple", 200000.00, "INR", "10004", "M", "Arjun Sethi", "LIVE", "2026-10"],
        ["1028", "Example Customer 05 Pvt Ltd", "Verbal", "Karnataka", "01-10-2026", "01-10-2026", "Spare", 1, 250000.00, "INR", "10005", "M", "Nikhil B", "LIVE", "2026-10"],
        ["1029", "Example Customer 06 Pvt Ltd", "Tender", "North East", "26-09-2026", "01-10-2026", "Pump", 1, 300000.00, "INR", "B", "M", "Rohan Das", "LIVE", "2026-10"],
        ["1030", "Example Customer 07 Pvt Ltd", "E-Mail", "Rajasthan", "01-10-2026", "01-10-2026", "Pump", 3, 350000.00, "INR", "B", "NM", "Meera Joshi", "LIVE", "2026-10"],
        ["1031", "Example Customer 08 Pvt Ltd", "Verbal", "Karnataka", "03-10-2026", "03-10-2026", "Pump", "Multiple", 400000.00, "INR", "10008", "M", "Nikhil B", "LIVE", "2026-10"],
        ["1032", "Example Customer 09 Pvt Ltd", "E-Mail", "North East", "01-10-2026", "03-10-2026", "Pump", 1, 450000.00, "INR", "B", "M", "Rohan Das", "LIVE", "2026-10"],
        ["1033", "Example Customer 10 Pvt Ltd", "Tender", "Tamil Nadu", "15-09-2026", "05-10-2026", "Pump", 4, 500000.00, "INR", "B", "NM", "Rohan Das", "LIVE", "2026-10"],
        ["1036", "Example Customer 11 Pvt Ltd", "E-Mail", "North East", "04-10-2026", "05-10-2026", "Spare", "Multiple", 550000.00, "INR", "OA", "NM", "Rohan Das", "Order Acquired", "2026-10"],
        ["1037", "Example Customer 12 Pvt Ltd", "E-Mail", "North India", "05-10-2026", "05-10-2026", "Pump", "Multiple", 600000.00, "INR", "B", "M", "Meera Joshi", "LIVE", "2026-10"],
        ["1039", "Example Customer 13 Pvt Ltd", "E-Mail", "Madhya Pradesh", "03-10-2026", "05-10-2026", "Spare", "Multiple", 650000.00, "INR", "D", "M", "Meera Joshi", "LIVE", "2026-10"],
        ["1040", "Example Customer 14 Pvt Ltd", "E-Mail", "Karnataka", "05-10-2026", "06-10-2026", "Pump", "Multiple", "Technical", "INR", "D", "M", "Nikhil B", "LIVE", "2026-10"],
        ["1041", "Example Customer 15 Pvt Ltd", "E-Mail", "Andhra Pradesh", "05-10-2026", "06-10-2026", "Pump", 5, 750000.00, "INR", "B", "M", "Rohan Das", "LIVE", "2026-10"],
        ["1046", "Example Customer 16 Pvt Ltd", "E-Mail", "Andhra Pradesh", "07-10-2026", "07-10-2026", "Pump+Spares", "Multiple", 800000.00, "INR", "OA", "M", "Rohan Das", "Order Acquired", "2026-10"],
        ["1057", "Example Customer 17 Pvt Ltd", "Spares", "Maharashtra", "08-10-2026", "09-10-2026", "Spare", "Multiple", 850000.00, "INR", "B", "M", "Arjun Sethi", "LIVE", "2026-10"]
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
