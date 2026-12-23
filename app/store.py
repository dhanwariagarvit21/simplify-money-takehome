"""SQLite persistence (stdlib sqlite3, WAL mode).

Decisions:
- Decimals are stored as TEXT. SQLite has no decimal type; REAL would
  reintroduce float error, INTEGER paise would complicate grams.
  TEXT round-trips Decimal exactly.
- Every meaningful action also writes an `events` row, so one user's
  journey is reconstructable from logs alone (assignment requirement).
- `idempotency_keys` maps a client-supplied key to the stored
  response, so a retried purchase/SIP-create returns the original
  result instead of charging twice (used from chunk 3).
"""

import json
import os
import sqlite3
from datetime import datetime, timezone

DB_PATH = os.environ.get("DB_PATH", "data/app.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS purchases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    amount_rupees TEXT NOT NULL,
    grams TEXT NOT NULL,
    price_per_gram TEXT NOT NULL,
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gifts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    recipient TEXT,
    amount_rupees TEXT NOT NULL,
    grams TEXT NOT NULL,
    price_per_gram TEXT NOT NULL,
    price_stale INTEGER NOT NULL DEFAULT 0,
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    amount_rupees TEXT NOT NULL,
    frequency TEXT NOT NULL,
    start_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    next_run_date TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL,
    ref_id INTEGER,
    amount_rupees TEXT NOT NULL,
    grams TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key TEXT PRIMARY KEY,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect(db_path: str | None = None) -> sqlite3.Connection:
    # Resolved at call time so tests/deployments can set DB_PATH in
    # the environment after import.
    if db_path is None:
        db_path = os.environ.get("DB_PATH", DB_PATH)
    if db_path != ":memory:":
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # Writers serialise on BEGIN IMMEDIATE (see purchases/sips); a
    # generous busy timeout makes a concurrent duplicate wait for the
    # first writer and then see its idempotency record, instead of
    # erroring with "database is locked".
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    # Migration for databases created before external_id existed:
    # the API accepts caller-supplied user ids (int or string), which
    # map to our internal integer primary key via this column.
    columns = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
    if "external_id" not in columns:
        conn.execute("ALTER TABLE users ADD COLUMN external_id TEXT")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_external_id"
        " ON users(external_id)"
    )
    # Chunk 3 migrations (additive only, safe on chunk 1/2 databases).
    _add_column(conn, "purchases", "sip_id", "INTEGER REFERENCES sips(id)")
    _add_column(conn, "purchases", "scheduled_date", "TEXT")
    _add_column(conn, "purchases", "price_stale", "INTEGER NOT NULL DEFAULT 0")
    _add_column(conn, "sips", "day_of_month", "INTEGER")
    _add_column(conn, "sips", "paused_at", "TEXT")
    _add_column(conn, "idempotency_keys", "scope", "TEXT")
    _add_column(conn, "idempotency_keys", "request_fingerprint", "TEXT")
    # One instalment per SIP per scheduled date, enforced by the DB
    # itself: even if tick logic had a bug, a double charge for the
    # same scheduled instalment cannot be inserted.
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_purchases_sip_schedule"
        " ON purchases(sip_id, scheduled_date)"
        " WHERE sip_id IS NOT NULL AND scheduled_date IS NOT NULL"
    )
    conn.commit()


def _add_column(conn, table, column, decl):
    columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def ensure_user(conn: sqlite3.Connection, external_id: str) -> int:
    """Return internal user id for a caller-supplied id, creating
    the user row on first sight. Idempotent."""
    # INSERT OR IGNORE + SELECT, not check-then-insert: concurrent
    # first requests for the same user would otherwise race the
    # unique external_id index (caught by the concurrent-duplicate
    # purchase test).
    conn.execute(
        "INSERT OR IGNORE INTO users (created_at, external_id)"
        " VALUES (?, ?)",
        (utcnow_iso(), external_id),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id FROM users WHERE external_id = ?", (external_id,)
    ).fetchone()
    return row[0]


def log_event(
    conn: sqlite3.Connection,
    user_id,
    type_: str,
    payload: dict,
    commit: bool = True,
) -> None:
    """Append one event. Payload values must be JSON-serializable;
    Decimals should be passed as strings by the caller.

    Execution code passes commit=False so the event lands in the same
    transaction as the purchase/ledger rows it describes: the log can
    never claim a charge that rolled back, or miss one that committed.
    """
    conn.execute(
        "INSERT INTO events (user_id, type, payload_json, created_at)"
        " VALUES (?, ?, ?, ?)",
        (user_id, type_, json.dumps(payload), utcnow_iso()),
    )
    if commit:
        conn.commit()


def find_user(conn: sqlite3.Connection, external_id: str):
    return conn.execute(
        "SELECT * FROM users WHERE external_id = ?", (external_id,)
    ).fetchone()
