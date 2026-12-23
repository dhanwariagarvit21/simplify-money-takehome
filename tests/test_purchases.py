"""Purchase execution tests: idempotency is the headline invariant —
nothing charges twice, under retries, key reuse, outages, or
concurrent duplicates."""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from app.price import provider
from app.purchases import execute_purchase


def buy(client, amount="10", key="k1", user="u1"):
    return client.post("/purchases", json={
        "user_id": user, "amount_rupees": amount,
        "idempotency_key": key})


def purchase_rows():
    conn = sqlite3.connect(os.environ["DB_PATH"])
    try:
        return conn.execute(
            "SELECT amount_rupees, grams FROM purchases ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def test_purchase_happy_path(client):
    r = buy(client, "100")
    assert r.status_code == 201
    body = r.json()
    assert body["amount_rupees"] == "100.00"
    assert body["grams"] == "0.0074"  # 100/13500, 4dp half-up
    assert body["price_stale"] is False
    assert body["status"] == "completed"
    assert body["idempotent_replay"] is False


def test_duplicate_key_same_payload_charges_once(client):
    first = buy(client)
    second = buy(client, "10.00")  # same payload, normalised
    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["idempotent_replay"] is True
    assert second.json()["purchase_id"] == first.json()["purchase_id"]
    assert len(purchase_rows()) == 1


def test_same_key_different_payload_is_409(client):
    assert buy(client, "10", "k1").status_code == 201
    r = buy(client, "20", "k1")
    assert r.status_code == 409
    assert len(purchase_rows()) == 1


def test_missing_idempotency_key_is_422(client):
    r = client.post("/purchases",
                    json={"user_id": "u1", "amount_rupees": "10"})
    assert r.status_code == 422
    assert "idempotency_key is required" in r.json()["detail"]
    assert purchase_rows() == []


@pytest.mark.parametrize("amount", ["-10", "0", "9.99", "0.01",
                                    "50001", "100000", "abc", 10.5, True])
def test_invalid_amounts_422_and_no_charge(client, amount):
    r = buy(client, amount, key=f"bad-{amount}")
    assert r.status_code == 422
    assert purchase_rows() == []


def test_fractional_paise_rounds_before_validation(client):
    # 10.005 -> 10.01 half-up, then validated (chunk 1 decision).
    r = buy(client, "10.005")
    assert r.status_code == 201
    assert r.json()["amount_rupees"] == "10.01"


def test_price_unavailable_503_no_charge_key_not_consumed(
        client, monkeypatch):
    monkeypatch.setenv("PRICE_SOURCE_DOWN", "1")
    r = buy(client)
    assert r.status_code == 503
    assert purchase_rows() == []
    # Same key succeeds once the source recovers: failure did not
    # burn the key.
    monkeypatch.delenv("PRICE_SOURCE_DOWN")
    r = buy(client)
    assert r.status_code == 201
    assert len(purchase_rows()) == 1


def test_stale_price_purchase_disclosed(client, monkeypatch):
    assert buy(client, "10", "k1").status_code == 201  # caches price
    provider._cached_at_monotonic -= 3600  # expire cache
    monkeypatch.setenv("PRICE_SOURCE_DOWN", "1")
    r = buy(client, "10", "k2")
    assert r.status_code == 201
    assert r.json()["price_stale"] is True
    assert r.json()["price_as_of"]  # original timestamp disclosed


def test_concurrent_duplicates_charge_once(client):
    # 8 threads, same key+payload: BEGIN IMMEDIATE serialises them;
    # exactly one charge, everyone gets the same purchase id.
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda _: execute_purchase("u1", "10", "race-key"),
            range(8)))
    assert len({r["purchase_id"] for r in results}) == 1
    assert sum(1 for r in results if not r["idempotent_replay"]) == 1
    assert len(purchase_rows()) == 1


def test_holdings_and_ledger_math_exact(client):
    buy(client, "10", "k1")
    buy(client, "100", "k2")
    buy(client, "500", "k3")
    holdings = client.get("/users/u1/holdings").json()
    assert holdings["purchase_count"] == 3
    assert holdings["total_invested_rupees"] == "610.00"
    expected_grams = sum(
        Decimal(g) for _, g in purchase_rows())
    assert Decimal(holdings["total_grams"]) == expected_grams

    ledger = client.get("/users/u1/ledger").json()["entries"]
    assert len(ledger) == 3
    assert sum(Decimal(e["amount_rupees"]) for e in ledger) == \
        Decimal("610.00")
    assert sum(Decimal(e["grams"]) for e in ledger) == expected_grams


def test_events_reconstruct_journey(client):
    client.post("/chat", json={
        "user_id": "u1", "message": "das rupaye ka sona kharidna hai"})
    buy(client, "10", "k1")
    buy(client, "-5", "k2")  # rejected attempt also logged
    types = [e["type"] for e in
             client.get("/users/u1/events").json()["events"]]
    assert types == ["chat_message", "purchase_executed",
                     "purchase_rejected"]


def test_unknown_user_holdings_404(client):
    assert client.get("/users/nobody/holdings").status_code == 404


def test_chat_confirm_executes_purchase(client):
    chat = client.post("/chat", json={
        "user_id": "u1", "message": "Buy ₹10 gold"}).json()
    assert chat["action"]["type"] == "confirm_purchase"
    r = client.post("/chat/confirm", json={
        "user_id": "u1", "action": chat["action"],
        "idempotency_key": "confirm-1"})
    assert r.status_code == 200
    assert r.json()["amount_rupees"] == "10.00"
    # Confirming twice with the same key does not double-charge.
    r2 = client.post("/chat/confirm", json={
        "user_id": "u1", "action": chat["action"],
        "idempotency_key": "confirm-1"})
    assert r2.json()["idempotent_replay"] is True
    assert len(purchase_rows()) == 1
