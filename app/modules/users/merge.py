"""merge.py - joins user accounts that were created more than once with the same e-mail."""
import json

from app.core import db, registry


def _user_columns():
    """Every (table, column) that points at a user."""
    out = {("comments", "user_id"), ("excel_uploads", "uploaded_by")}
    for m in registry.all_modules():
        for table, columns, _indexes in m.ddl():
            out |= {(table, c) for c, _type in columns if c in ("created_by", "updated_by")}
        for owner, table in [(m, m.table)] + [(c, c.table) for c in m.children]:
            out |= {(table, f.name) for f in owner.fields
                    if f.stored and f.kind == "ref" and getattr(f, "module", None) == "users"}
    return sorted(out)


def merge_duplicate_users():
    """Merge accounts with the same e-mail, name and role into the oldest active one - the one
    the login has always used, so its password stays valid. Returns (merged, not_merged)."""
    groups = {}
    for u in db.q("SELECT id, full_name, email, role, active FROM users WHERE COALESCE(email, '') != '' "
                  "ORDER BY COALESCE(active, 0) DESC, id"):
        groups.setdefault(u["email"].strip().lower(), []).append(u)
    merged, not_merged = [], []
    for email, users in groups.items():
        if len(users) < 2:
            continue
        if len({(" ".join((u["full_name"] or "").split()).lower(), u["role"]) for u in users}) > 1:
            not_merged.append(email)        # same address but different people or roles: an admin must decide
            continue
        keep = users[0]["id"]
        extra = [u["id"] for u in users[1:]]
        marks = ",".join("?" * len(extra))
        for table, col in _user_columns():
            db.execute('UPDATE "%s" SET "%s"=? WHERE "%s" IN (%s)' % (table, col, col, marks), [keep, *extra])
        # The Excel download compares the engineer with the one set at import time.
        for o in db.q("SELECT id, register_data FROM offers WHERE assigned_engineer_id=? AND register_data IS NOT NULL", (keep,)):
            data = json.loads(o["register_data"])
            if data["converted"].get("assigned_engineer_id") in extra:
                data["converted"]["assigned_engineer_id"] = keep
                db.execute("UPDATE offers SET register_data=? WHERE id=?", (json.dumps(data, ensure_ascii=False), o["id"]))
        for uid in extra:                   # one draft per user: the kept account's own draft wins
            db.execute("UPDATE OR IGNORE offer_drafts SET user_id=? WHERE user_id=?", (keep, uid))
        db.execute("DELETE FROM offer_drafts WHERE user_id IN (%s)" % marks, extra)
        db.execute("DELETE FROM users WHERE id IN (%s)" % marks, extra)
        merged.append({"email": email, "name": users[0]["full_name"], "kept": keep, "removed": extra})
    db.ensure_unique_emails()
    db.get_db().commit()
    return merged, not_merged
