"""Chunk 4: gift gold execution.

POST /gifts {user_id, amount_rupees, recipient?, idempotency_key}
and POST /chat/confirm with a ``confirm_gift`` action (params:
amount_rupees, optional recipient).

Same money rules as purchases (app.purchases), deliberately:
- Idempotency key required. Same key+payload replays the original
  response; same key, different payload (including a different
  recipient) is a 409.
- Amount re-validated at execution; the chat quote is never trusted.
  Invalid -> 422, ``gift_rejected`` event, key not consumed.
- Price re-fetched at execution. Stale cached price proceeds with
  ``price_stale`` disclosed; PriceUnavailable -> 503, nothing
  charged, ``gift_failed_price_unavailable`` event, key not
  consumed so the client can retry with it.
- Gift + ledger + event + idempotency record commit in one
  BEGIN IMMEDIATE transaction.

Holdings choice: gifted grams are *not* part of the sender's
holdings totals — the gold has left their account. Holdings report
gifts separately (``total_gifted_rupees`` / ``total_gifted_grams`` /
``gift_count``) so the outflow is still visible, and the ledger
carries a ``gift_sent`` entry. The recipient is an identifier only
(name/phone/whatever the client supplies, or unnamed): there is no
recipient account or claim flow in this take-home, so no other
user's holdings are credited.
"""

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import execution, money, store
from .price import PriceUnavailable, provider as default_provider

router = APIRouter()

MAX_RECIPIENT_CHARS = 200


class GiftRequest(BaseModel):
    user_id: int | str
    # Any, not float/str: money.parse_amount is the single boundary
    # that decides what an amount may be (floats/bools rejected).
    amount_rupees: Any
    recipient: str | None = None
    idempotency_key: str | None = None


def _normalise_recipient(recipient) -> str | None:
    """Optional recipient identifier; blank means unnamed gift."""
    if recipient is None:
        return None
    if not isinstance(recipient, str) or len(recipient) > MAX_RECIPIENT_CHARS:
        raise HTTPException(
            status_code=422,
            detail=(
                "recipient must be a string of at most "
                f"{MAX_RECIPIENT_CHARS} chars"
            ),
        )
    return recipient.strip() or None


def execute_gift(
    external_user_id: str,
    raw_amount,
    recipient,
    idempotency_key,
    price_provider=None,
) -> dict:
    """Execute (or replay) a gift. Raises HTTPException with
    409/422/503 semantics; used by POST /gifts and POST /chat/confirm."""
    key = execution.require_idempotency_key(idempotency_key)
    recipient = _normalise_recipient(recipient)
    provider = price_provider or default_provider
    # Fingerprint on the normalised amount when parseable, so "100",
    # 100 and "100.00" are the same payload; unparseable amounts
    # fingerprint on their raw form. Recipient is part of the
    # payload: reusing a key for a different recipient is a 409.
    try:
        amount_key = str(money.to_rupees(raw_amount))
    except money.InvalidAmount:
        amount_key = f"raw:{raw_amount!r}"
    fp = execution.fingerprint(
        "gift",
        {
            "user_id": external_user_id,
            "amount_rupees": amount_key,
            "recipient": recipient,
        },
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
                    "gift_rejected",
                    {
                        "external_user_id": external_user_id,
                        "amount_rupees": str(raw_amount),
                        "recipient": recipient,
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
                    "gift_failed_price_unavailable",
                    {
                        "external_user_id": external_user_id,
                        "amount_rupees": str(amount),
                        "recipient": recipient,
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

            grams = money.grams_for(amount, price.price_per_gram)
            created_at = store.utcnow_iso()
            cur = conn.execute(
                "INSERT INTO gifts"
                " (user_id, recipient, amount_rupees, grams,"
                "  price_per_gram, price_stale, idempotency_key,"
                "  created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    user_pk,
                    recipient,
                    str(amount),
                    str(grams),
                    str(price.price_per_gram),
                    1 if price.stale else 0,
                    key,
                    created_at,
                ),
            )
            gift_id = cur.lastrowid
            conn.execute(
                "INSERT INTO ledger"
                " (user_id, kind, ref_id, amount_rupees, grams,"
                "  created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    user_pk,
                    "gift_sent",
                    gift_id,
                    str(amount),
                    str(grams),
                    created_at,
                ),
            )
            result = {
                "gift_id": gift_id,
                "recipient": recipient,
                "amount_rupees": str(amount),
                "grams": str(grams),
                "price_per_gram": str(price.price_per_gram),
                "price_stale": price.stale,
                "price_as_of": price.as_of.isoformat(),
                "price_source": price.source,
                "status": "completed",
                "created_at": created_at,
            }
            response = {"user_id": external_user_id, **result,
                        "idempotent_replay": False}
            store.log_event(
                conn,
                user_pk,
                "gift_executed",
                {"external_user_id": external_user_id, **result},
                commit=False,
            )
            execution.store_idempotency(conn, key, "gift", fp, response)
            conn.commit()
            return response
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    finally:
        conn.close()


@router.post("/gifts", status_code=201)
def create_gift(request: GiftRequest):
    result = execute_gift(
        str(request.user_id),
        request.amount_rupees,
        request.recipient,
        request.idempotency_key,
    )
    # 201 for the charge itself, 200 for an idempotent replay.
    return JSONResponse(
        result, status_code=200 if result["idempotent_replay"] else 201)
