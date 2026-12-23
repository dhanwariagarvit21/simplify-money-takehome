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


def connect(db_path: str = DB_PATH) -> sqlite3.Connection:
    if db_path != ":memory:":
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def log_event(conn: sqlite3.Connection, user_id, type_: str, payload: dict) -> None:
    """Append one event. Payload values must be JSON-serializable;
    Decimals should be passed as strings by the caller."""
    conn.execute(
        "INSERT INTO events (user_id, type, payload_json, created_at)"
        " VALUES (?, ?, ?, ?)",
        (user_id, type_, json.dumps(payload), utcnow_iso()),
    )
    conn.commit()
