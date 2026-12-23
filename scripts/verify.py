"""Golden-path verification: boots the app in-process (TestClient,
throwaway database) and walks the whole journey a reviewer would:

health -> chat buy intent -> confirm purchase -> duplicate purchase
(idempotency) -> chat gift -> confirm gift -> duplicate gift ->
SIP create -> tick 3 instalments -> re-tick (no
double charge) -> pause -> tick while paused -> holdings/ledger/
events reconstruction.

Prints PASS/FAIL per step; exit code 0 only if every step passes.
Run:  python scripts/verify.py
"""

import os
import sys
import tempfile

# Must be set before importing the app so the real data/app.db is
# never touched by verification.
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "verify.db")
os.environ.pop("PRICE_SOURCE_DOWN", None)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

FAILURES = []


def check(name, condition, detail=""):
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail else ""))
    if not condition:
        FAILURES.append(name)


def main() -> int:
    with TestClient(app) as c:
        r = c.get("/health")
        check("health", r.status_code == 200 and r.json() == {"status": "ok"})

        r = c.post("/chat", json={
            "user_id": "verify-user",
            "message": "das rupaye ka sona kharidna hai"})
        chat = r.json()
        check("chat buy intent (Hinglish)",
              chat["intent"] == "buy_gold_one_time"
              and chat["action"]["type"] == "confirm_purchase",
              chat["reply"])

        r = c.post("/chat/confirm", json={
            "user_id": "verify-user", "action": chat["action"],
            "idempotency_key": "verify-buy-1"})
        purchase = r.json()
        check("confirm purchase executes",
              r.status_code == 200
              and purchase["amount_rupees"] == "10.00"
              and purchase["grams"] == "0.0007",
              f"{purchase.get('amount_rupees')} -> "
              f"{purchase.get('grams')} g")

        r = c.post("/purchases", json={
            "user_id": "verify-user", "amount_rupees": "10",
            "idempotency_key": "verify-buy-1"})
        check("duplicate purchase replays, no double charge",
              r.status_code == 200 and r.json()["idempotent_replay"]
              and r.json()["purchase_id"] == purchase["purchase_id"])

        r = c.post("/chat", json={
            "user_id": "verify-user",
            "message": "gift 100 gold to my sister"})
        chat = r.json()
        check("chat gift intent",
              chat["intent"] == "gift_gold"
              and chat["action"]["type"] == "confirm_gift",
              chat["reply"])

        action = chat["action"]
        action["params"]["recipient"] = "sister"
        r = c.post("/chat/confirm", json={
            "user_id": "verify-user", "action": action,
            "idempotency_key": "verify-gift-1"})
        gift = r.json()
        check("confirm gift executes",
              r.status_code == 200
              and gift["amount_rupees"] == "100.00"
              and gift["recipient"] == "sister",
              f"{gift.get('amount_rupees')} -> "
              f"{gift.get('grams')} g for {gift.get('recipient')}")

        r = c.post("/gifts", json={
            "user_id": "verify-user", "amount_rupees": "100",
            "recipient": "sister",
            "idempotency_key": "verify-gift-1"})
        check("duplicate gift replays, no double charge",
              r.status_code == 200 and r.json()["idempotent_replay"]
              and r.json()["gift_id"] == gift["gift_id"])

        r = c.post("/sips", json={
            "user_id": "verify-user", "amount_rupees": "100",
            "frequency": "monthly", "start_date": "2026-01-31",
            "idempotency_key": "verify-sip-1"})
        sip = r.json()
        check("SIP created (monthly, 31st anchor)",
              r.status_code == 201 and sip["next_run_date"] == "2026-01-31")

        r = c.post("/sips/tick", json={"as_of_date": "2026-03-31"})
        tick = r.json()
        dates = [e["scheduled_date"] for e in tick["executed"]]
        check("tick executes 3 instalments (Jan31/Feb28/Mar31 clamp)",
              tick["executed_count"] == 3
              and dates == ["2026-01-31", "2026-02-28", "2026-03-31"],
              ", ".join(dates))

        r = c.post("/sips/tick", json={"as_of_date": "2026-03-31"})
        check("re-tick charges nothing",
              r.json()["executed_count"] == 0)

        r = c.post(f"/sips/{sip['sip_id']}/pause", json={})
        check("pause SIP", r.json()["status"] == "paused")
        r = c.post("/sips/tick", json={"as_of_date": "2026-05-31"})
        check("tick while paused executes nothing",
              r.json()["executed_count"] == 0)

        holdings = c.get("/users/verify-user/holdings").json()
        check("holdings: ₹310 invested, 4 purchases, ₹100 gifted "
              "(gift not in holdings)",
              holdings["total_invested_rupees"] == "310.00"
              and holdings["purchase_count"] == 4
              and holdings["total_gifted_rupees"] == "100.00"
              and holdings["gift_count"] == 1,
              f"grams={holdings['total_grams']} "
              f"gifted_grams={holdings['total_gifted_grams']}")

        ledger = c.get("/users/verify-user/ledger").json()["entries"]
        check("ledger has 5 entries (purchase + gift + 3 instalments)",
              len(ledger) == 5
              and [e["kind"] for e in ledger]
              == ["purchase", "gift_sent"] + ["sip_instalment"] * 3)

        events = c.get("/users/verify-user/events").json()["events"]
        types = [e["type"] for e in events]
        check("events reconstruct the journey",
              types == ["chat_message", "purchase_executed",
                        "chat_message", "gift_executed",
                        "sip_created",
                        "sip_instalment_executed",
                        "sip_instalment_executed",
                        "sip_instalment_executed",
                        "sip_paused"],
              " -> ".join(types))

    print()
    if FAILURES:
        print(f"VERIFY FAILED: {len(FAILURES)} step(s): {FAILURES}")
        return 1
    print("VERIFY PASSED: golden path OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
