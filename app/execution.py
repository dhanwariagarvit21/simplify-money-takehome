"""Shared execution primitives: idempotency + purchase/ledger writes.

The money invariant of this service: **nothing charges twice.**
Three independent layers enforce it:

1. Client idempotency keys (required on purchase/SIP-create). The
   first successful response is stored against the key together with
   a fingerprint of the request payload. A retry with the same key
   and payload returns the stored response; the same key with a
   *different* payload is a 409, because reusing a key for a
   different charge is a client bug we must surface, not absorb.
2. ``BEGIN IMMEDIATE`` transactions around the
   check-key -> write-rows -> store-response sequence, so two
   concurrent duplicates serialise: the second waits (busy_timeout),
   then sees the first's committed key and replays it.
3. Database uniqueness: ``purchases.idempotency_key`` is UNIQUE, and
   a partial unique index on ``(sip_id, scheduled_date)`` makes a
   duplicate SIP instalment un-insertable even if tick logic errs.

Failed attempts (invalid amount, price unavailable, duplicate SIP)
deliberately do **not** consume the idempotency key: the client may
fix the request / retry after the outage with the same key. Only a
committed success is stored.
"""

import hashlib
import json
import sqlite3
from decimal import Decimal

from fastapi import HTTPException

from . import money, store


def require_idempotency_key(key) -> str:
    """Idempotency keys are required, not optional.

    Why: a purchase endpoint without a key cannot distinguish "user
    double-tapped" / "network retry" from "user wants two purchases".
    Requiring the key makes the safe behaviour the only behaviour.
    """
    if key is None or (isinstance(key, str) and not key.strip()):
        raise HTTPException(
            status_code=422,
            detail=(
                "idempotency_key is required: send a unique key per "
                "intended charge so retries never double-charge"
            ),
        )
    if not isinstance(key, str) or len(key) > 200:
        raise HTTPException(
            status_code=422,
            detail="idempotency_key must be a string of at most 200 chars",
        )
    return key


def fingerprint(scope: str, payload: dict) -> str:
    canonical = json.dumps(
        {"scope": scope, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def check_idempotency(conn, key: str, fp: str) -> dict | None:
    """Return stored response for a replay, raise 409 on key reuse
    with a different payload, or None if the key is new.

    Must be called inside BEGIN IMMEDIATE so the check and the
    subsequent write are atomic against concurrent duplicates.
    """
    row = conn.execute(
        "SELECT request_fingerprint, response_json FROM idempotency_keys"
        " WHERE key = ?",
        (key,),
    ).fetchone()
    if row is None:
        return None
    if row["request_fingerprint"] != fp:
        raise HTTPException(
            status_code=409,
            detail=(
                "idempotency_key was already used with a different "
                "request payload; use a new key for a new charge"
            ),
        )
    response = json.loads(row["response_json"])
    response["idempotent_replay"] = True
    return response


def store_idempotency(conn, key: str, scope: str, fp: str, response: dict):
    """Persist the successful response. Caller commits."""
    conn.execute(
        "INSERT INTO idempotency_keys"
        " (key, scope, request_fingerprint, response_json, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (key, scope, fp, json.dumps(response), store.utcnow_iso()),
    )


def validated_amount_or_422(raw) -> Decimal:
    try:
        return money.validate_amount(raw)
    except money.InvalidAmount as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def insert_purchase(
    conn: sqlite3.Connection,
    *,
    user_pk: int,
    amount: Decimal,
    price,  # app.price.GoldPrice
    idempotency_key: str | None,
    sip_id: int | None = None,
    scheduled_date: str | None = None,
) -> dict:
    """Insert purchase + ledger rows. Caller owns the transaction
    and writes the matching event (commit=False) before committing,
    so purchase, ledger, and log land atomically or not at all."""
    grams = money.grams_for(amount, price.price_per_gram)
    created_at = store.utcnow_iso()
    cur = conn.execute(
        "INSERT INTO purchases"
        " (user_id, amount_rupees, grams, price_per_gram,"
        "  idempotency_key, sip_id, scheduled_date, price_stale,"
        "  created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            user_pk,
            str(amount),
            str(grams),
            str(price.price_per_gram),
            idempotency_key,
            sip_id,
            scheduled_date,
            1 if price.stale else 0,
            created_at,
        ),
    )
    purchase_id = cur.lastrowid
    conn.execute(
        "INSERT INTO ledger"
        " (user_id, kind, ref_id, amount_rupees, grams, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            user_pk,
            "sip_instalment" if sip_id is not None else "purchase",
            purchase_id,
            str(amount),
            str(grams),
            created_at,
        ),
    )
    return {
        "purchase_id": purchase_id,
        "amount_rupees": str(amount),
        "grams": str(grams),
        "price_per_gram": str(price.price_per_gram),
        "price_stale": price.stale,
        "price_as_of": price.as_of.isoformat(),
        "price_source": price.source,
        "sip_id": sip_id,
        "scheduled_date": scheduled_date,
        "status": "completed",
        "created_at": created_at,
    }
