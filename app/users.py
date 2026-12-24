"""Chunk 3: holdings / ledger / events — journey reconstruction.

GET /users/{user_id}/holdings  totals (exact Decimal sums) + SIPs
GET /users/{user_id}/ledger    every money movement, chronological
GET /users/{user_id}/events    every logged event, chronological

Together these satisfy "one user's journey reconstructable from
logs alone": chat messages, confirmations, purchases, instalments,
failures, and rejections all appear in /events in order.
"""

import json
from decimal import Decimal

from fastapi import APIRouter, HTTPException

from . import money, store
from .sips import _sip_view

router = APIRouter()


def _user_or_404(conn, external_user_id: str):
    row = store.find_user(conn, external_user_id)
    if row is None:
        raise HTTPException(
            status_code=404, detail=f"user {external_user_id!r} not found")
    return row


@router.get("/users/{user_id}/holdings")
def holdings(user_id: str) -> dict:
    conn = store.connect()
    try:
        store.init_db(conn)
        user = _user_or_404(conn, user_id)
        purchases = conn.execute(
            "SELECT amount_rupees, grams FROM purchases WHERE user_id = ?",
            (user["id"],),
        ).fetchall()
        total_invested = sum(
            (Decimal(r["amount_rupees"]) for r in purchases), Decimal("0"))
        total_grams = sum(
            (Decimal(r["grams"]) for r in purchases), Decimal("0"))
        # Gifted gold has left the sender's account, so it is NOT in
        # the holdings totals above; it is reported separately so
        # the outflow stays visible (see app/gifts.py).
        gift_rows = conn.execute(
            "SELECT amount_rupees, grams FROM gifts WHERE user_id = ?",
            (user["id"],),
        ).fetchall()
        total_gifted = sum(
            (Decimal(r["amount_rupees"]) for r in gift_rows), Decimal("0"))
        total_gifted_grams = sum(
            (Decimal(r["grams"]) for r in gift_rows), Decimal("0"))
        sip_rows = conn.execute(
            "SELECT * FROM sips WHERE user_id = ? ORDER BY id",
            (user["id"],),
        ).fetchall()
        sips = [_sip_view(r, user_id) for r in sip_rows]
        return {
            "user_id": user_id,
            "total_grams": str(money.to_grams(total_grams)),
            "total_invested_rupees": str(money.to_rupees(total_invested)),
            "purchase_count": len(purchases),
            "gift_count": len(gift_rows),
            "total_gifted_rupees": str(money.to_rupees(total_gifted)),
            "total_gifted_grams": str(money.to_grams(total_gifted_grams)),
            "active_sip_count": sum(
                1 for s in sips if s["status"] == "active"),
            "sips": sips,
        }
    finally:
        conn.close()


@router.get("/users/{user_id}/ledger")
def ledger(user_id: str) -> dict:
    conn = store.connect()
    try:
        store.init_db(conn)
        user = _user_or_404(conn, user_id)
        rows = conn.execute(
            "SELECT * FROM ledger WHERE user_id = ? ORDER BY id",
            (user["id"],),
        ).fetchall()
        entries = [{
            "ledger_id": r["id"],
            "kind": r["kind"],
            "ref_id": r["ref_id"],
            "amount_rupees": r["amount_rupees"],
            "grams": r["grams"],
            "created_at": r["created_at"],
        } for r in rows]
        return {"user_id": user_id, "entries": entries}
    finally:
        conn.close()


@router.get("/users/{user_id}/events")
def events(user_id: str) -> dict:
    conn = store.connect()
    try:
        store.init_db(conn)
        user = _user_or_404(conn, user_id)
        rows = conn.execute(
            "SELECT * FROM events WHERE user_id = ? ORDER BY id",
            (user["id"],),
        ).fetchall()
        return {
            "user_id": user_id,
            "events": [{
                "event_id": r["id"],
                "type": r["type"],
                "payload": json.loads(r["payload_json"]),
                "created_at": r["created_at"],
            } for r in rows],
        }
    finally:
        conn.close()
