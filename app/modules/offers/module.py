"""
offers - Phase 1: offers submitted to customers, revisions (0972 -> 0972A), assignment to engineers,
rating A-D, draft saving, and full access for Application & Marketing & Admin.
"""
import json
from flask import flash, jsonify, redirect, request, url_for
from app import choices as C
from app.core import db, roles as R
from app.core.fields import (Bool, Choice, Computed, Date, File, Int, Money, Quantity, Ref, Text)
from app.core.module import Action, Module, Related, ValidationError, Widget
from app.core.util import SQL_TODAY, next_revision, now_iso, split_offer_no, today_iso, yesterday_iso
from app.core.widgets import rows_widget
from app.modules.customers.module import customer_block, customer_values, resolve_customer

ENGINEER_SQL = "role IN ('application', 'marketing') AND active=1"


class OfferStatusChoice(Choice):
    def display(self, value):
        if value in ("Open", "LIVE"):
            return "LIVE"
        return super().display(value)


FIELDS = [
    *customer_block(),
    Ref("customer_id", "Customer", module="customers", form=False),
    Int("contact_id", hidden=True),

    Text("offer_no", "Offer no", required=True, unique=True, section="Offer", max_length=30,
         help="Revisions are created with the 'Create revision' button (0972 -> 0972A)."),
    Text("base_no", hidden=True),
    Text("revision", "Rev", form=False, list=False),
    Date("offer_date", "Offer date", required=True, default="@today"),
    Choice("region", "Region", choices=C.REGIONS, required=True),
    Text("enquiry_no", "Enquiry / RFQ no", section="Enquiry"),
    Date("enquiry_date", "Enquiry date"),
    Choice("enquiry_mode", "Enquiry mode", choices=C.ENQUIRY_MODES),

    Choice("item_type", "Pump / Spare / Both", choices=C.ITEM_TYPES, required=True, section="Scope & price"),
    Choice("moc", "Metallic / Non-Metallic", choices=C.MOC, required=True),
    Quantity("quantity", "Quantity", min=1, required=True, help="Enter a number or select Multiple."),
    Money("quoted_value", "Quoted value", required=True, min=0, summary=True),
    Choice("currency", "Currency of quote", choices=C.CURRENCIES, required=True, default="INR"),
    File("offer_pdf", "Offer (PDF)", required=True),

    Ref("assigned_engineer_id", "Assigned engineer", module="users", where=ENGINEER_SQL,
        section="Offer status"),
    Choice("rating", "Rating", choices=C.RATINGS, badge=True, help="Set when creating or adding a follow-up."),
    OfferStatusChoice("status", "Status", choices=C.OFFER_STATUSES, default="LIVE", badge=True),
    Date("next_followup_date", "Next follow-up"),
    Bool("is_latest", "Current version", form=False, default=1),

    Computed("month", "Month", sql="strftime('%Y-%m', t.offer_date)", list=False),
    Computed("followup_count", "Follow-ups", sql="(SELECT COUNT(*) FROM followups f WHERE f.offer_id = t.id)", value="int", list=False),
    Computed("last_followup", "Last follow-up", sql="(SELECT MAX(f.followup_date) FROM followups f WHERE f.offer_id = t.id)", value="date", list=False),

    # Comma-separated list of field names that were auto-filled with dummy values
    # on Excel import. Rendered in purple until the user edits that field.
    Text("dummy_fields", form=False, list=False, hidden=True),
    # JSON written by the Excel import: the register's own wording and month sheet (see export_value).
    Text("register_data", form=False, list=False, hidden=True),
    Computed("crm_status", "CRM status", sql="t.status", list=False, filter=False),
]


# ---------------------------------------------------------------- scope & hooks
def scope(user):
    # Admin and Application users see ALL offers
    # Marketing users see only offers assigned to them
    if R.is_marketing(user):
        return "q.assigned_engineer_id = ?", [user["id"]]
    return None, []


def row_permission(action, user, row):
    # Admin, Application, and Marketing have identical functionality
    return True


def prepare(data, old, user):
    if not old and not data.get("assigned_engineer_id"):
        data["assigned_engineer_id"] = user["id"]


def validate(data, old, user):
    base, rev = split_offer_no(data["offer_no"])
    if not base:
        raise ValidationError({"offer_no": "Offer no must end with digits, optionally followed by revision letters (0972, 0972A)"})
    if data.get("enquiry_date") and data.get("offer_date") and data["offer_date"] < data["enquiry_date"]:
        raise ValidationError({"offer_date": "Offer date cannot be before the enquiry date"})


def before_save(data, old, user):
    data["base_no"], data["revision"] = split_offer_no(data["offer_no"])
    data["customer_id"], data["contact_id"] = resolve_customer(data, user["id"], data.get("region"))
    if not old:
        data["is_latest"] = 1
        db.execute("UPDATE offers SET is_latest=0 WHERE base_no=?", (data["base_no"],))


def after_save(row, old, user):
    # When an offer is submitted/saved, clear any active draft for this user
    if not old:
        db.execute("DELETE FROM offer_drafts WHERE user_id=?", (user["id"],))
    elif old and old.get("status") != row.get("status"):
        body = f"Status updated from '{old.get('status')}' to '{row.get('status')}' by {user['full_name']}."
        db.execute(
            "INSERT INTO comments (entity, entity_id, user_id, body, created_at) VALUES ('offers', ?, ?, ?, datetime('now', 'localtime'))",
            (row["id"], user["id"], body)
        )


def extra_values(row):
    return customer_values(row)


def panel(ctx, user):
    if not ctx.get("base_no"):
        return None
    revs = db.q("SELECT offer_no, is_latest FROM offers WHERE base_no=? ORDER BY id", (ctx["base_no"],))
    if len(revs) < 2:
        return None
    return [("Revision history", "  >  ".join(r["offer_no"] + (" (current)" if r["is_latest"] else "") for r in revs))]


def row_class(row):
    if row.get("status") in ("Open", "LIVE") and row.get("is_latest") and row.get("next_followup_date") and row.get("next_followup_date") <= today_iso():
        return "row-red" if row.get("next_followup_date") < today_iso() else "row-yellow"


def prefill(args, user):
    # If opening /offers/new, check if a saved draft exists for this user
    if not args.get("id"):
        row = db.q1("SELECT data FROM offer_drafts WHERE user_id=?", (user["id"],))
        if row and row.get("data"):
            try:
                d = json.loads(row["data"])
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
    return {}


# ---------------------------------------------------------------- revision action
def make_revision(row, user, data):
    rev = next_revision(row["revision"] or "")
    cols = {f.name: row.get(f.name) for f in module.stored_fields}
    cols.update(offer_no=row["base_no"] + rev, revision=rev, is_latest=1, offer_pdf=None, offer_date=today_iso(),
                register_data=None)
    new_id = module.insert(cols, user["id"])
    db.execute("UPDATE offers SET is_latest=0 WHERE base_no=? AND id != ?", (row["base_no"], new_id))
    return ("Revision %s created. Update the price if needed and attach the revised offer PDF." % (row["base_no"] + rev),
            url_for("offers.edit", id=new_id))


def _get_user_offers(user):
    """List of (id, offer_no) tuples for the edit-offer dropdown, scoped to user."""
    rows = module.fetch(user, where="q.is_latest = 1", order="q.offer_no")
    return [(r["id"], r["offer_no"]) for r in rows]


# ---------------------------------------------------------------- custom routes (drafts + edit offer)
def routes(bp):
    from flask import g, render_template

    # ---- Edit Offer (selector page) ----
    @bp.route("/edit-offer", methods=["GET", "POST"])
    def edit_select():
        if not module.can("edit", g.user):
            from flask import abort
            abort(403)
        if request.method == "POST":
            # POST = save the edited offer
            offer_id = request.form.get("_offer_id")
            if not offer_id:
                flash("No offer selected.", "error")
                return redirect(url_for("offers.edit_select"))
            row = module.get(int(offer_id), g.user)
            if not row:
                flash("Offer not found or access denied.", "error")
                return redirect(url_for("offers.edit_select"))
            from app.core.crud import process_form, _save, _form_values
            res = process_form(module, row, g.user)
            if not res["errors"]:
                rid = _save(module, row, res, g.user)
                if rid:
                    flash("Offer updated.", "ok")
                    return redirect(url_for("offers.view", id=rid))
            # re-render with errors
            values = {f.name: (res["raw"].get(f.name) if f.kind != "file" else None) for f in module.form_fields}
            values.update({k: v for k, v in res["raw"].items() if k not in values})
            offers_list = _get_user_offers(g.user)
            return render_template("offer_edit.html", module=module, row=row, values=values,
                                   errors=res["errors"], offers=offers_list)
        # GET - show the selector page
        offer_id = request.args.get("id")
        row = None
        values = {}
        errors = {}
        if offer_id:
            row = module.get(int(offer_id), g.user)
            if row:
                from app.core.crud import _form_values
                values, _src = _form_values(module, row, g.user)
        offers_list = _get_user_offers(g.user)
        return render_template("offer_edit.html", module=module, row=row, values=values,
                               errors=errors, offers=offers_list)

    @bp.route("/get-offer-data")
    def get_offer_data():
        if not g.user:
            return jsonify({"ok": False, "error": "Not logged in"}), 401
        offer_id = request.args.get("id")
        offer_no = request.args.get("offer_no", "").strip()
        row = None
        if offer_id:
            row = module.get(int(offer_id), g.user)
        elif offer_no:
            rows = module.fetch(g.user, where="lower(q.offer_no) = lower(?)", params=[offer_no])
            row = rows[0] if rows else None
        if not row:
            return jsonify({"ok": False, "error": "Offer not found"})
        vals = {}
        ev = customer_values(row)
        combined = dict(row, **ev)
        for f in module.form_fields:
            v = combined.get(f.name)
            if v is None:
                vals[f.name] = ""
            elif f.kind == "file":
                vals[f.name] = ""  # files can't be pre-filled via JSON
            else:
                vals[f.name] = str(v) if not isinstance(v, str) else v
        vals["id"] = row["id"]
        return jsonify({"ok": True, "data": vals})

    @bp.route("/save-draft", methods=["POST"])
    def save_draft():
        if not g.user or not module.can("create", g.user):
            return jsonify({"ok": False, "error": "Not permitted"}), 403
        data = {}
        for k in request.form:
            if k not in ("_csrf", "_next"):
                data[k] = request.form[k]
        db.execute(
            "INSERT INTO offer_drafts (user_id, data, updated_at) VALUES (?, ?, datetime('now', 'localtime')) "
            "ON CONFLICT(user_id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
            (g.user["id"], json.dumps(data))
        )
        db.get_db().commit()
        r = db.q1("SELECT updated_at FROM offer_drafts WHERE user_id=?", (g.user["id"],))
        saved_at = r["updated_at"] if r else now_iso()
        return jsonify({"ok": True, "saved_at": saved_at})

    @bp.route("/get-draft")
    def get_draft():
        if not g.user:
            return jsonify({"ok": False, "error": "Not logged in"}), 401
        r = db.q1("SELECT data, updated_at FROM offer_drafts WHERE user_id=?", (g.user["id"],))
        if not r or not r.get("data"):
            return jsonify({"ok": False, "has_draft": False})
        return jsonify({"ok": True, "has_draft": True, "data": json.loads(r["data"]), "updated_at": r["updated_at"]})

    @bp.route("/discard-draft", methods=["POST"])
    def discard_draft():
        if not g.user:
            return jsonify({"ok": False}), 401
        db.execute("DELETE FROM offer_drafts WHERE user_id=?", (g.user["id"],))
        db.get_db().commit()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.is_json:
            return jsonify({"ok": True})
        flash("Draft discarded.", "ok")
        return redirect(url_for("offers.new"))

    # ---- Upload Excel Data (Admin only) ----
    @bp.route("/upload-excel", methods=["GET", "POST"])
    def upload_excel():
        if not R.is_admin(g.user):
            from flask import abort
            abort(403)
        from app.modules.offers.importer import import_excel_offers, list_excel_uploads
        result = None
        if request.method == "POST":
            f = request.files.get("excel_file")
            if not f or not f.filename:
                flash("Please choose an Excel or CSV file (.xlsx, .xlsm, .csv) to upload.", "error")
            elif not f.filename.lower().endswith((".xlsx", ".xlsm", ".xls", ".csv")):
                flash("Invalid file format. Please upload a valid .xlsx, .xlsm, .xls, or .csv file.", "error")
            else:
                try:
                    result = import_excel_offers(f, g.user["id"], filename=f.filename)
                    if result.get("ok"):
                        left_out = len(result["not_imported"])
                        msg = (
                            f"Import complete: {result['created_offers']} offer(s) created, "
                            f"{result['updated_offers']} offer(s) updated, "
                            f"{len(result['created_users'])} new marketing engineer(s) registered."
                            + (f" {left_out} row(s) were not imported - see below." if left_out else "")
                        )
                        flash(msg, "ok")
                    else:
                        flash(f"Error processing Excel file: {result.get('error')}", "error")
                except Exception as e:
                    flash(f"Failed to process file: {str(e)}", "error")
        uploaded_sheets = list_excel_uploads()
        return render_template("upload_excel.html", module=module, result=result, uploaded_sheets=uploaded_sheets)

    @bp.route("/upload-excel/<int:upload_id>/open")
    def open_uploaded_excel(upload_id):
        if not R.is_admin(g.user):
            from flask import abort
            abort(403)
        from flask import abort, send_file
        from app.core import uploads
        from app.modules.offers.importer import get_excel_upload
        row = get_excel_upload(upload_id)
        if not row:
            abort(404)
        path = uploads.abs_path(row["stored_path"])
        if not path.exists():
            abort(404)
        ext = path.suffix.lower()
        mime_map = {
            ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ".xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
            ".xls": "application/vnd.ms-excel",
            ".csv": "text/csv",
        }
        return send_file(
            path,
            mimetype=mime_map.get(ext, "application/octet-stream"),
            download_name=row["filename"],
            as_attachment=False,
        )

    @bp.route("/upload-excel/<int:upload_id>/delete", methods=["POST"])
    def delete_uploaded_excel(upload_id):
        if not R.is_admin(g.user):
            from flask import abort
            abort(403)
        from app.modules.offers.importer import delete_excel_upload
        res = delete_excel_upload(upload_id)
        if not res:
            flash("Uploaded Excel sheet not found.", "error")
        else:
            flash(
                f"Removed '{res['filename']}' and deleted {res['deleted_offers']} offer(s) from the CRM and dashboard.",
                "ok",
            )
        return redirect(url_for("offers.upload_excel"))

    @bp.route("/download-template")
    def download_template():
        if not R.is_admin(g.user):
            from flask import abort
            abort(403)
        from flask import Response
        from app.modules.offers.importer import generate_sample_excel_template
        data = generate_sample_excel_template()
        return Response(
            data,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="offers_sample_template.xlsx"'}
        )



# ---------------------------------------------------------------- widgets
COLS = ["offer_no", "customer_id", "quoted_value", "rating", "next_followup_date"]


def w_followups(user):
    where = "is_latest=1 AND status IN ('Open', 'LIVE') AND next_followup_date <= " + SQL_TODAY
    if R.is_marketing(user):
        where += " AND (assigned_engineer_id = %d OR created_by = %d)" % (user["id"], user["id"])
    return rows_widget(module, user, order="next_followup_date", columns=COLS, where=where,
                       cls=lambda r: "row-red" if r["next_followup_date"] < today_iso() else "row-yellow")


# Excel download: same columns, headings and wording as the Enquiry Register, then the CRM-only columns.
EXPORT_COLS = ["offer_no", "customer_id", "enquiry_mode", "region", "enquiry_date", "offer_date", "item_type", "quantity",
               "quoted_value", "currency", "rating", "moc", "assigned_engineer_id", "status", "month",
               "crm_status", "revision", "enquiry_no", "next_followup_date", "is_latest", "followup_count", "last_followup"]
REGISTER_HEADERS = {
    "customer_id": "Customer", "enquiry_mode": "Enquiry Type", "enquiry_date": "Enq Received on",
    "offer_date": "Offer Sent on", "item_type": "Item", "quantity": "Nos", "quoted_value": "Offered Price",
    "currency": "Currency", "moc": "MOC", "assigned_engineer_id": "Person",
}
REGISTER_WORDS = {      # for offers entered in the CRM, or changed there after the import
    "enquiry_mode": {"Email": "E-mail"}, "item_type": {"Both": "Pump+Spare"},
    "moc": {"Metallic only": "M", "Non-Metallic only": "NM", "Both Metallic and Non-Metallic": "M/NM"},
}


def _register(row):
    if "_register" not in row:
        row["_register"] = json.loads(row.get("register_data") or "{}")
    return row["_register"]


def export_month(row):
    """The register sheet the offer came from; otherwise the month of the offer date."""
    return _register(row).get("month") or (row.get("offer_date") or "")[:7]


def export_value(row, field, value):
    """The cell as written in the register, unless the value was changed in the CRM since."""
    name, reg = field.name, _register(row)
    written = reg.get("written", {})
    if name in written:
        text = written[name]
        if name == "month":
            return text
        if name == "customer_id":
            unchanged = str(text).lower() == str(value or "").lower()
        else:
            unchanged = row.get(name) == reg["converted"].get(name) or (
                name == "quantity" and str(row.get(name)) == str(reg["converted"].get(name)))
        if unchanged:
            if field.kind == "date" and value:
                return value                    # a real date, also where the register has it as text
            if field.kind == "money" and value is not None:
                return float(text) if isinstance(text, (int, float)) else value
            return text
    return REGISTER_WORDS.get(name, {}).get(value, value)


module = Module(
    "offers", "Offer", FIELDS, plural="Offers", label_sql="{t}.offer_no || ' - ' || COALESCE((SELECT name FROM customers c WHERE c.id = {t}.customer_id), '')",
    access={"view": R.ALL, "create": [R.ADMIN, R.APPLICATION, R.MARKETING], "edit": [R.ADMIN, R.APPLICATION, R.MARKETING], "delete": [],
            "export": R.ALL},
    scope=scope, row_permission=row_permission,
    list_fields=["offer_no", "offer_date", "customer_id", "region", "item_type", "moc", "quantity", "quoted_value",
                 "currency", "rating", "status", "assigned_engineer_id", "next_followup_date", "offer_pdf", "is_latest"],
    default_filters={"is_latest": "1"}, default_order="offer_date DESC, id DESC",
    prefill=prefill, prepare=prepare, validate=validate, before_save=before_save, after_save=after_save,
    extra_values=extra_values, allow_blank_on_edit=True, export_month_field="offer_date", export_order_field="offer_no",
    export_fields=EXPORT_COLS, export_headers=REGISTER_HEADERS, export_value=export_value, export_month=export_month, panel=panel, row_class=row_class, routes=routes, nav=("Sales", 10),
    actions=[Action("revise", "Create revision", make_revision, roles=[R.ADMIN, R.APPLICATION, R.MARKETING], when=lambda r, u: bool(r["is_latest"]),
                    confirm="Create the next revision of this offer?")],
    related=[Related("followups", "offer_id", "Follow-up history", add_label="Add follow-up / rate this offer")],
    widgets=[],
    intro="Offers submitted to customers. Use the filters in the header row; the Excel button exports exactly what you see.",
)
