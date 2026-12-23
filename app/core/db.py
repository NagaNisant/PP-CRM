"""
db.py - SQLite access + automatic schema sync.

Tables are created / extended automatically from the Field definitions in each
module.py, so adding a field to a module never needs a separate migration.
One transaction per request: committed on success, rolled back on error.
"""
import sqlite3
from flask import current_app, g

CORE_DDL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity TEXT NOT NULL, entity_id INTEGER NOT NULL,
    user_id INTEGER, body TEXT NOT NULL, created_at TEXT);
CREATE INDEX IF NOT EXISTS idx_comments_entity ON comments(entity, entity_id);
CREATE TABLE IF NOT EXISTS offer_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL UNIQUE,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS excel_uploads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    uploaded_by INTEGER,
    uploaded_at TEXT NOT NULL,
    total_rows INTEGER DEFAULT 0,
    created_offers INTEGER DEFAULT 0,
    updated_offers INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS excel_upload_offers (
    upload_id INTEGER NOT NULL,
    offer_id INTEGER NOT NULL,
    PRIMARY KEY (upload_id, offer_id));
CREATE INDEX IF NOT EXISTS idx_excel_upload_offers_offer ON excel_upload_offers(offer_id);
"""


def connect(path):
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=OFF")
    return conn


def get_db():
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE"])
    return g.db


def _teardown(exc):
    conn = g.pop("db", None)
    if conn is not None:
        try:
            conn.rollback() if exc else conn.commit()
        finally:
            conn.close()


def init_app(app):
    app.teardown_appcontext(_teardown)


def q(sql, params=()):
    return [dict(r) for r in get_db().execute(sql, params).fetchall()]


def q1(sql, params=()):
    r = get_db().execute(sql, params).fetchone()
    return dict(r) if r else None


def execute(sql, params=()):
    return get_db().execute(sql, params)


def get_meta(key, default=None):
    r = q1("SELECT value FROM meta WHERE key=?", (key,))
    return r["value"] if r else default


def set_meta(key, value):
    execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


# --------------------------------------------------------------- schema sync
def ensure_table(table, columns, indexes=()):
    """columns: list of (name, sql_type). Creates the table or adds missing columns."""
    db = get_db()
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    if not exists:
        cols = ", ".join('"%s" %s' % c for c in columns)
        db.execute('CREATE TABLE "%s" (id INTEGER PRIMARY KEY AUTOINCREMENT, %s)' % (table, cols))
    else:
        have = {r["name"] for r in db.execute('PRAGMA table_info("%s")' % table)}
        for name, typ in columns:
            if name not in have:
                db.execute('ALTER TABLE "%s" ADD COLUMN "%s" %s' % (table, name, typ))
    for col in indexes:
        db.execute('CREATE INDEX IF NOT EXISTS "idx_%s_%s" ON "%s"("%s")' % (table, col, table, col))


def ensure_unique_emails():
    """Let the database itself refuse a second account with the same e-mail. Skipped while
    old duplicates exist: join those with `python manage.py merge-users`."""
    db = get_db()
    if not db.execute("SELECT 1 FROM users WHERE COALESCE(email, '') != '' GROUP BY lower(trim(email)) HAVING COUNT(*) > 1").fetchone():
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_users_email ON users(lower(trim(email))) WHERE COALESCE(email, '') != ''")


def sync_schema(modules):
    db = get_db()
    db.executescript(CORE_DDL)
    for m in modules:
        for table, columns, indexes in m.ddl():
            ensure_table(table, columns, indexes)
    has_offers = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='offers'").fetchone()
    if has_offers:
        db.execute("UPDATE offers SET status='LIVE' WHERE status='Open'")
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone():
        ensure_unique_emails()
    db.commit()
