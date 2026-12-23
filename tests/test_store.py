from app import store


def test_schema_and_event_log():
    conn = store.connect(":memory:")
    store.init_db(conn)

    cur = conn.execute(
        "INSERT INTO users (created_at) VALUES (?)", (store.utcnow_iso(),)
    )
    user_id = cur.lastrowid
    store.log_event(conn, user_id, "user_created", {"via": "test"})

    rows = conn.execute(
        "SELECT type, payload_json FROM events WHERE user_id = ?", (user_id,)
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["type"] == "user_created"

    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    assert {
        "users",
        "purchases",
        "sips",
        "ledger",
        "events",
        "idempotency_keys",
    } <= tables
