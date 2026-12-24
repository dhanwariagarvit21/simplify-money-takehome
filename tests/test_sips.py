"""SIP lifecycle + tick tests: schedule arithmetic (31st clamp),
duplicate protection, state machine, tick idempotency, and the
price-down instalment policy."""

from decimal import Decimal


def create(client, amount="100", frequency="monthly",
           start="2026-01-31", key="s1", user="u1", **extra):
    return client.post("/sips", json={
        "user_id": user, "amount_rupees": amount,
        "frequency": frequency, "start_date": start,
        "idempotency_key": key, **extra})


def tick(client, as_of):
    return client.post("/sips/tick", json={"as_of_date": as_of}).json()


def test_create_sip_monthly_anchor(client):
    r = create(client)
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "active"
    assert body["day_of_month"] == 31
    assert body["next_run_date"] == "2026-01-31"


def test_create_sip_idempotent_replay(client):
    first = create(client)
    second = create(client)
    assert second.status_code == 200
    assert second.json()["sip_id"] == first.json()["sip_id"]
    assert second.json()["idempotent_replay"] is True


def test_duplicate_active_sip_409_then_force(client):
    first = create(client, key="s1")
    dup = create(client, key="s2")
    assert dup.status_code == 409
    assert dup.json()["detail"]["existing_sip_id"] == \
        first.json()["sip_id"]
    forced = create(client, key="s3", force=True)
    assert forced.status_code == 201
    assert forced.json()["sip_id"] != first.json()["sip_id"]


def test_create_sip_validation(client):
    assert create(client, frequency="yearly").status_code == 422
    assert create(client, amount="5").status_code == 422
    assert create(client, frequency="weekly",
                  day_of_month=15).status_code == 422
    assert create(client, day_of_month=32).status_code == 422
    r = client.post("/sips", json={
        "user_id": "u1", "amount_rupees": "100",
        "frequency": "monthly"})
    assert r.status_code == 422  # idempotency key required


def test_tick_three_monthly_instalments_jan31_clamp(client):
    create(client)  # ₹100 monthly from 2026-01-31
    result = tick(client, "2026-03-31")
    assert result["executed_count"] == 3
    assert [e["scheduled_date"] for e in result["executed"]] == [
        "2026-01-31", "2026-02-28", "2026-03-31"]
    holdings = client.get("/users/u1/holdings").json()
    assert holdings["purchase_count"] == 3
    assert holdings["total_invested_rupees"] == "300.00"
    assert holdings["sips"][0]["next_run_date"] == "2026-04-30"


def test_tick_idempotent_retick_charges_nothing(client):
    create(client)
    assert tick(client, "2026-03-31")["executed_count"] == 3
    again = tick(client, "2026-03-31")
    assert again["executed_count"] == 0
    assert client.get("/users/u1/holdings").json()[
        "purchase_count"] == 3


def test_tick_daily_and_weekly(client):
    create(client, amount="10", frequency="daily",
           start="2026-12-20", key="d1")
    create(client, amount="50", frequency="weekly",
           start="2026-12-20", key="w1")
    result = tick(client, "2026-12-23")
    daily = [e for e in result["executed"]
             if e["amount_rupees"] == "10.00"]
    weekly = [e for e in result["executed"]
              if e["amount_rupees"] == "50.00"]
    assert [e["scheduled_date"] for e in daily] == [
        "2026-12-20", "2026-12-21", "2026-12-22", "2026-12-23"]
    assert [e["scheduled_date"] for e in weekly] == ["2026-12-20"]


def test_pause_resume_cancel_state_machine(client):
    sip_id = create(client).json()["sip_id"]
    r = client.post(f"/sips/{sip_id}/pause", json={})
    assert r.json()["status"] == "paused" and r.json()["changed"]
    # Repeat pause: idempotent, no error.
    r = client.post(f"/sips/{sip_id}/pause", json={})
    assert r.status_code == 200
    assert r.json()["status"] == "paused" and not r.json()["changed"]
    # Paused SIP does not tick.
    assert tick(client, "2026-06-30")["executed_count"] == 0

    r = client.post(f"/sips/{sip_id}/resume", json={})
    assert r.json()["status"] == "active" and r.json()["changed"]
    r = client.post(f"/sips/{sip_id}/resume", json={})
    assert r.status_code == 200 and not r.json()["changed"]

    r = client.post(f"/sips/{sip_id}/cancel", json={})
    assert r.json()["status"] == "cancelled"
    assert r.json()["next_run_date"] is None
    # Repeat cancel idempotent; pause/resume out of cancelled 409.
    assert client.post(f"/sips/{sip_id}/cancel",
                       json={}).status_code == 200
    assert client.post(f"/sips/{sip_id}/pause",
                       json={}).status_code == 409
    assert client.post(f"/sips/{sip_id}/resume",
                       json={}).status_code == 409
    assert tick(client, "2027-01-31")["executed_count"] == 0


def test_transition_unknown_sip_404(client):
    assert client.post("/sips/999/pause", json={}).status_code == 404


def test_tick_price_down_instalment_failed_and_skipped(
        client, monkeypatch):
    create(client, start="2026-01-15")
    monkeypatch.setenv("PRICE_SOURCE_DOWN", "1")
    result = tick(client, "2026-02-15")
    assert result["executed_count"] == 0
    assert result["failed_count"] == 2  # Jan 15 + Feb 15
    # Schedule advanced past the failures: no catch-up charge later.
    monkeypatch.delenv("PRICE_SOURCE_DOWN")
    result = tick(client, "2026-02-15")
    assert result["executed_count"] == 0
    result = tick(client, "2026-03-15")
    assert result["executed_count"] == 1
    types = [e["type"] for e in
             client.get("/users/u1/events").json()["events"]]
    assert types.count("sip_instalment_failed") == 2
    assert "sip_instalment_executed" in types


def test_ledger_matches_purchases_after_tick(client):
    create(client)
    tick(client, "2026-03-31")
    ledger = client.get("/users/u1/ledger").json()["entries"]
    assert [e["kind"] for e in ledger] == ["sip_instalment"] * 3
    assert sum(Decimal(e["amount_rupees"]) for e in ledger) == \
        Decimal("300.00")
    holdings = client.get("/users/u1/holdings").json()
    assert sum(Decimal(e["grams"]) for e in ledger) == \
        Decimal(holdings["total_grams"])


def test_chat_confirm_creates_sip(client):
    chat = client.post("/chat", json={
        "user_id": "u1",
        "message": "har mahine 100 ka gold SIP"}).json()
    assert chat["action"]["type"] == "confirm_sip"
    r = client.post("/chat/confirm", json={
        "user_id": "u1", "action": chat["action"],
        "idempotency_key": "confirm-sip-1"})
    assert r.status_code == 200
    assert r.json()["frequency"] == "monthly"
    assert r.json()["amount_rupees"] == "100.00"
    assert r.json()["status"] == "active"


def test_chat_confirm_resume_sip(client):
    sip_id = create(client).json()["sip_id"]
    assert client.post(f"/sips/{sip_id}/pause", json={}).json()["status"] \
        == "paused"
    chat = client.post("/chat", json={
        "user_id": "u1", "message": f"resume SIP {sip_id}"}).json()
    assert chat["intent"] == "resume_sip"
    assert chat["action"] == {"type": "resume_sip",
                               "params": {"sip_id": sip_id}}
    r = client.post("/chat/confirm", json={
        "user_id": "u1", "action": chat["action"]})
    assert r.status_code == 200
    assert r.json()["status"] == "active"
    # Without sip_id, confirm refuses rather than guessing.
    r = client.post("/chat/confirm", json={
        "user_id": "u1",
        "action": {"type": "resume_sip", "params": {}}})
    assert r.status_code == 422
