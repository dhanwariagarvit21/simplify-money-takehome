"""Chunk 3: one-time gold purchase execution.

POST /purchases {user_id, amount_rupees, idempotency_key}

- Amount validated by app.money (₹10-₹50,000, Decimal, floats
  rejected). Invalid -> 422, nothing written except a
  ``purchase_rejected`` event so the attempt is still in the log.
- Price from app.price. Stale cached price: purchase proceeds and
  the response discloses ``price_stale`` + ``price_as_of``.
  PriceUnavailable: 503, nothing charged, event logged, and the
  idempotency key is NOT consumed so the client can retry.
- Idempotency key required (see app.execution for why). Same
  key+payload replays the original response; same key, different
  payload is a 409.
- Purchase + ledger + event + idempotency record commit in one
  BEGIN IMMEDIATE transaction.
"""

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import execution, money, store
from .price import PriceUnavailable, provider as default_provider

router = APIRouter()


class PurchaseRequest(BaseModel):
    user_id: int | str
    # Any, not float/str: money.parse_amount is the single boundary
    # that decides what an amount may be (floats/bools rejected).
    amount_rupees: Any
    idempotency_key: str | None = None


def execute_purchase(
    external_user_id: str,
    raw_amount,
    idempotency_key,
    price_provider=None,
) -> dict:
    """Execute (or replay) a one-time purchase. Raises HTTPException
    with 409/422/503 semantics; used by POST /purchases and
    POST /chat/confirm."""
    key = execution.require_idempotency_key(idempotency_key)
    provider = price_provider or default_provider
    # Fingerprint on the normalised amount when parseable, so "10",
    # 10 and "10.00" are the same payload; unparseable amounts
    # fingerprint on their raw form.
    try:
        amount_key = str(money.to_rupees(raw_amount))
    except money.InvalidAmount:
        amount_key = f"raw:{raw_amount!r}"
    fp = execution.fingerprint(
        "purchase",
        {"user_id": external_user_id, "amount_rupees": amount_key},
    )

    conn = store.connect()
    try:
        store.init_db(conn)
        user_pk = store.ensure_user(conn, external_user_id)
        conn.execute("BEGIN IMMEDIATE")
        try:
            replay = execution.check_idempotency(conn, key, fp)
            if replay is not None:
                conn.commit()
                return replay

            try:
                amount = execution.validated_amount_or_422(raw_amount)
            except HTTPException as exc:
                store.log_event(
                    conn,
                    user_pk,
                    "purchase_rejected",
                    {
                        "external_user_id": external_user_id,
                        "amount_rupees": str(raw_amount),
                        "reason": exc.detail,
                    },
                    commit=False,
                )
                conn.commit()
                raise

            try:
                price = provider.get_price()
            except PriceUnavailable as exc:
                store.log_event(
                    conn,
                    user_pk,
                    "purchase_failed_price_unavailable",
                    {
                        "external_user_id": external_user_id,
                        "amount_rupees": str(amount),
                        "reason": str(exc),
                    },
                    commit=False,
                )
                conn.commit()
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "gold price unavailable; nothing was charged. "
                        "Retry with the same idempotency_key."
                    ),
                ) from exc

            result = execution.insert_purchase(
                conn,
                user_pk=user_pk,
                amount=amount,
                price=price,
                idempotency_key=key,
            )
            response = {"user_id": external_user_id, **result,
                        "idempotent_replay": False}
            store.log_event(
                conn,
                user_pk,
                "purchase_executed",
                {"external_user_id": external_user_id, **result},
                commit=False,
            )
            execution.store_idempotency(conn, key, "purchase", fp, response)
            conn.commit()
            return response
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    finally:
        conn.close()


@router.post("/purchases", status_code=201)
def create_purchase(request: PurchaseRequest):
    result = execute_purchase(
        str(request.user_id), request.amount_rupees, request.idempotency_key
    )
    # 201 for the charge itself, 200 for an idempotent replay.
    return JSONResponse(
        result, status_code=200 if result["idempotent_replay"] else 201)
