"""Gift execution tests (chunk 4): confirm_gift executes through
POST /chat/confirm under the same money rules as purchases —
idempotency required, amount re-validated, price re-fetched, an
outage charges nothing and does not burn the key."""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.gifts import execute_gift
from app.price import provider


def gift(client, amount="100", key="g1", user="u1", recipient="sister"):
    return client.post("/gifts", json={
        "user_id": user, "amount_rupees": amount,
        "recipient": recipient, "idempotency_key": key})


def gift_rows():
    conn = sqlite3.connect(os.environ["DB_PATH"])
    try:
        return conn.execute(
            "SELECT amount_rupees, grams, recipient FROM gifts ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def test_gift_happy_path(client):
    r = gift(client, "100")
    assert r.status_code == 201
    body = r.json()
    assert body["amount_rupees"] == "100.00"
    assert body["grams"] == "0.0074"  # 100/13500, 4dp half-up
    assert body["recipient"] == "sister"
    assert body["price_stale"] is False
    assert body["status"] == "completed"
    assert body["idempotent_replay"] is False


def test_gift_recipient_optional_unnamed(client):
    r = client.post("/gifts", json={
        "user_id": "u1", "amount_rupees": "50",
        "idempotency_key": "g1"})
    assert r.status_code == 201
    assert r.json()["recipient"] is None
    # Blank recipient normalises to unnamed, same payload on replay.
    r2 = client.post("/gifts", json={
        "user_id": "u1", "amount_rupees": "50.00", "recipient": "  ",
        "idempotency_key": "g1"})
    assert r2.status_code == 200
    assert r2.json()["idempotent_replay"] is True
    assert len(gift_rows()) == 1


def test_duplicate_key_same_payload_charges_once(client):
    first = gift(client)
    second = gift(client, "100.00")  # same payload, normalised
    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["idempotent_replay"] is True
    assert second.json()["gift_id"] == first.json()["gift_id"]
    assert len(gift_rows()) == 1


@pytest.mark.parametrize("amount,recipient", [
    ("200", "sister"),      # different amount
    ("100", "mother"),      # different recipient
    ("100", None),          # recipient dropped
])
def test_same_key_different_payload_is_409(client, amount, recipient):
    assert gift(client, "100", "g1", recipient="sister").status_code == 201
    r = gift(client, amount, "g1", recipient=recipient)
    assert r.status_code == 409
    assert len(gift_rows()) == 1


def test_missing_idempotency_key_is_422(client):
    r = client.post("/gifts",
                    json={"user_id": "u1", "amount_rupees": "100"})
    assert r.status_code == 422
    assert "idempotency_key is required" in r.json()["detail"]
    assert gift_rows() == []


@pytest.mark.parametrize("amount", ["-100", "0", "9.99", "50001",
                                    "abc", 10.5, True])
def test_invalid_amounts_422_no_charge_key_not_consumed(client, amount):
    r = gift(client, amount, key="g-bad")
    assert r.status_code == 422
    assert gift_rows() == []
    # The failed attempt did not burn the key.
    assert gift(client, "100", key="g-bad").status_code == 201
    assert len(gift_rows()) == 1


def test_price_unavailable_503_no_charge_key_not_consumed(
        client, monkeypatch):
    monkeypatch.setenv("PRICE_SOURCE_DOWN", "1")
    r = gift(client)
    assert r.status_code == 503
    assert gift_rows() == []
    monkeypatch.delenv("PRICE_SOURCE_DOWN")
    r = gift(client)
    assert r.status_code == 201
    assert len(gift_rows()) == 1


def test_stale_price_gift_disclosed(client, monkeypatch):
    assert gift(client, "100", "g1").status_code == 201  # caches price
    provider._cached_at_monotonic -= 3600  # expire cache
    monkeypatch.setenv("PRICE_SOURCE_DOWN", "1")
    r = gift(client, "100", "g2")
    assert r.status_code == 201
    assert r.json()["price_stale"] is True
    assert r.json()["price_as_of"]  # original timestamp disclosed


def test_concurrent_duplicates_charge_once(client):
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda _: execute_gift("u1", "100", "sister", "race-key"),
            range(8)))
    assert len({r["gift_id"] for r in results}) == 1
    assert sum(1 for r in results if not r["idempotent_replay"]) == 1
    assert len(gift_rows()) == 1


def test_chat_confirm_executes_gift(client):
    chat = client.post("/chat", json={
        "user_id": "u1",
        "message": "gift 100 gold to my sister"}).json()
    assert chat["action"]["type"] == "confirm_gift"
    action = chat["action"]
    # Client names the recipient at confirmation time.
    action["params"]["recipient"] = "sister"
    r = client.post("/chat/confirm", json={
        "user_id": "u1", "action": action,
        "idempotency_key": "confirm-gift-1"})
    assert r.status_code == 200
    assert r.json()["amount_rupees"] == "100.00"
    assert r.json()["recipient"] == "sister"
    # Confirming twice with the same key does not double-charge.
    r2 = client.post("/chat/confirm", json={
        "user_id": "u1", "action": action,
        "idempotency_key": "confirm-gift-1"})
    assert r2.json()["idempotent_replay"] is True
    assert len(gift_rows()) == 1


def test_chat_confirm_gift_without_key_is_422(client):
    chat = client.post("/chat", json={
        "user_id": "u1", "message": "gift 100 gold"}).json()
    r = client.post("/chat/confirm", json={
        "user_id": "u1", "action": chat["action"]})
    assert r.status_code == 422
    assert gift_rows() == []


def test_gift_not_in_sender_holdings_but_in_ledger_and_events(client):
    client.post("/purchases", json={
        "user_id": "u1", "amount_rupees": "100",
        "idempotency_key": "buy-1"})
    gift(client, "100", "g1")

    holdings = client.get("/users/u1/holdings").json()
    # Gifted gold left the account: holdings show only the purchase,
    # with the gift reported separately.
    assert holdings["total_invested_rupees"] == "100.00"
    assert holdings["total_grams"] == "0.0074"
    assert holdings["purchase_count"] == 1
    assert holdings["gift_count"] == 1
    assert holdings["total_gifted_rupees"] == "100.00"
    assert holdings["total_gifted_grams"] == "0.0074"

    ledger = client.get("/users/u1/ledger").json()["entries"]
    assert [e["kind"] for e in ledger] == ["purchase", "gift_sent"]

    types = [e["type"] for e in
             client.get("/users/u1/events").json()["events"]]
    assert types == ["purchase_executed", "gift_executed"]


def test_gift_failures_logged_in_events(client, monkeypatch):
    gift(client, "-5", "g1")  # rejected
    monkeypatch.setenv("PRICE_SOURCE_DOWN", "1")
    gift(client, "100", "g2")  # price unavailable
    types = [e["type"] for e in
             client.get("/users/u1/events").json()["events"]]
    assert types == ["gift_rejected", "gift_failed_price_unavailable"]
    assert gift_rows() == []
