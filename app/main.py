"""FastAPI application entrypoint.

Chunk 1: app boots, /health answers, database initialised.
Chunk 2: POST /chat conversation engine (app/conversation.py).
Chunk 3: purchase + SIP execution, holdings/ledger/events, and
POST /chat/confirm bridging chat actions to execution.
Chunk 4: gift execution (confirm_gift + POST /gifts).
"""

from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from . import conversation, gifts, purchases, sips, store, users


@asynccontextmanager
async def lifespan(_app: FastAPI):
    conn = store.connect()
    try:
        store.init_db(conn)
    finally:
        conn.close()
    yield


app = FastAPI(
    title="Kuber Gold Backend (Simplify Money take-home)", lifespan=lifespan
)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


app.include_router(conversation.router)  # POST /chat
app.include_router(purchases.router)     # POST /purchases
app.include_router(gifts.router)         # POST /gifts
app.include_router(sips.router)          # /sips create/pause/resume/cancel/tick
app.include_router(users.router)         # /users/{id}/holdings|ledger|events


class ChatConfirmRequest(BaseModel):
    user_id: int | str
    action: dict[str, Any]
    idempotency_key: str | None = None


@app.post("/chat/confirm")
def chat_confirm(request: ChatConfirmRequest) -> dict:
    """Execute a confirm_* action previously returned by POST /chat.

    The client shows the chat reply, the user confirms, and the
    client posts the action back here with an idempotency key.
    Amounts are re-validated and the price is re-fetched at
    execution time (the chat quote is never trusted as the charge),
    so a stale or tampered action cannot transact at a made-up
    price. pause/resume/cancel actions need params.sip_id; confirm_gift
    takes an optional params.recipient identifier.
    """
    action_type = request.action.get("type")
    params = request.action.get("params") or {}
    external_user_id = str(request.user_id)

    if action_type == "confirm_purchase":
        return purchases.execute_purchase(
            external_user_id,
            params.get("amount_rupees"),
            request.idempotency_key,
        )
    if action_type == "confirm_sip":
        return sips.create_sip(
            external_user_id,
            params.get("amount_rupees"),
            params.get("frequency", ""),
            params.get("start_date"),
            params.get("day_of_month"),
            request.idempotency_key,
            bool(params.get("force", False)),
        )
    if action_type == "confirm_gift":
        return gifts.execute_gift(
            external_user_id,
            params.get("amount_rupees"),
            params.get("recipient"),
            request.idempotency_key,
        )
    if action_type in ("pause_sip", "resume_sip", "cancel_sip"):
        sip_id = params.get("sip_id")
        if sip_id is None:
            raise HTTPException(
                status_code=422,
                detail=f"{action_type} requires params.sip_id",
            )
        return sips.transition_sip(
            int(sip_id),
            {"pause_sip": "pause", "resume_sip": "resume",
             "cancel_sip": "cancel"}[action_type],
            external_user_id,
        )
    raise HTTPException(
        status_code=422,
        detail=f"unsupported action type {action_type!r}; expected "
               "confirm_purchase, confirm_sip, confirm_gift, pause_sip, "
               "resume_sip, or cancel_sip",
    )
