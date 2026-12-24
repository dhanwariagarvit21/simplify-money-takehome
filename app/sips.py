"""Chunk 3: recurring gold SIP lifecycle + scheduler tick.

Endpoints:
- POST /sips {user_id, amount_rupees, frequency, start_date?,
  day_of_month?, idempotency_key, force?}
- POST /sips/{id}/pause | /resume | /cancel
- POST /sips/tick {as_of_date?}  (scheduler entrypoint; also the
  demo/walkthrough driver: create a SIP, tick, watch instalments)

Deliberate behaviours (assignment edge cases):
- Duplicate creation: same idempotency key+payload replays the
  original SIP. A *different* key creating an identical active SIP
  (same user/amount/frequency) is a 409 naming the existing SIP id,
  unless force=true — double-tapping "create SIP" must not silently
  double a user's monthly commitment, but a user who genuinely
  wants two identical SIPs can say so explicitly.
- State machine: active -> paused -> active; active/paused ->
  cancelled (terminal). Repeating the current state's transition
  (pause a paused SIP, cancel a cancelled SIP) returns the current
  state with no error — safe under retries. Resuming/cancelling
  *out of* cancelled is a 409. On resume, next_run_date shifts by
  the paused duration so instalments are skipped, not caught up in
  a lump.
- Monthly anchor: day_of_month (default: start_date's day) is
  preserved across short months: Jan 31 -> Feb 28 -> Mar 31.
- Tick executes every due instalment up to as_of_date, each as a
  purchase+ledger+event in the tick's transaction, advancing
  next_run_date. Re-ticking the same as_of executes nothing new
  (next_run has moved past it; a unique (sip_id, scheduled_date)
  index backs this up in the DB).
- Price unavailable during tick: that instalment is recorded as a
  ``sip_instalment_failed`` event and the schedule advances — we do
  not retry-charge later for a missed date, because a surprise
  catch-up debit is worse than a skipped instalment the user can
  see in their log. Stale price: instalment executes, disclosed.
"""

import calendar
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import execution, money, store
from .price import PriceUnavailable, provider as default_provider

router = APIRouter()

FREQUENCIES = ("daily", "weekly", "monthly")
MAX_INSTALMENTS_PER_TICK = 1000  # runaway-schedule guard


# ---------------------------------------------------------------------------
# Schedule arithmetic
# ---------------------------------------------------------------------------

def _clamped(year: int, month: int, anchor_day: int) -> date:
    return date(year, month, min(anchor_day, calendar.monthrange(year, month)[1]))


def first_run(start: date, frequency: str, anchor_day: int | None) -> date:
    """First instalment date on/after start. For monthly with an
    explicit anchor different from start's day, the first run is
    the next clamped anchor date on/after start."""
    if frequency != "monthly" or anchor_day is None:
        return start
    candidate = _clamped(start.year, start.month, anchor_day)
    if candidate >= start:
        return candidate
    year, month = (start.year + 1, 1) if start.month == 12 else (
        start.year, start.month + 1)
    return _clamped(year, month, anchor_day)


def advance(current: date, frequency: str, anchor_day: int | None) -> date:
    if frequency == "daily":
        return current + timedelta(days=1)
    if frequency == "weekly":
        return current + timedelta(days=7)
    # monthly: anchor day preserved, clamped to month end
    year, month = (current.year + 1, 1) if current.month == 12 else (
        current.year, current.month + 1)
    return _clamped(year, month, anchor_day or current.day)


def _parse_date(raw, field: str) -> date:
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw))
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail=f"{field} must be an ISO date (YYYY-MM-DD), got {raw!r}",
        ) from None


def _sip_view(row, external_user_id: str | None = None) -> dict:
    return {
        "sip_id": row["id"],
        "user_id": external_user_id,
        "amount_rupees": row["amount_rupees"],
        "frequency": row["frequency"],
        "start_date": row["start_date"],
        "day_of_month": row["day_of_month"],
        "status": row["status"],
        "next_run_date": row["next_run_date"],
        "created_at": row["created_at"],
    }


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------

class SipCreateRequest(BaseModel):
    user_id: int | str
    amount_rupees: Any
    frequency: str
    start_date: str | None = None
    day_of_month: int | None = None
    idempotency_key: str | None = None
    force: bool = False


def create_sip(
    external_user_id: str,
    raw_amount,
    frequency: str,
    start_date_raw=None,
    day_of_month: int | None = None,
    idempotency_key=None,
    force: bool = False,
) -> dict:
    key = execution.require_idempotency_key(idempotency_key)
    if frequency not in FREQUENCIES:
        raise HTTPException(
            status_code=422,
            detail=f"frequency must be one of {FREQUENCIES}, got {frequency!r}",
        )
    if day_of_month is not None:
        if frequency != "monthly":
            raise HTTPException(
                status_code=422,
                detail="day_of_month only applies to monthly SIPs",
            )
        if not 1 <= day_of_month <= 31:
            raise HTTPException(
                status_code=422, detail="day_of_month must be 1-31")
    start = (_parse_date(start_date_raw, "start_date")
             if start_date_raw else date.today())
    anchor = day_of_month if frequency == "monthly" else None
    if frequency == "monthly" and anchor is None:
        anchor = start.day
    try:
        amount_key = str(money.to_rupees(raw_amount))
    except money.InvalidAmount:
        amount_key = f"raw:{raw_amount!r}"
    fp = execution.fingerprint("sip_create", {
        "user_id": external_user_id,
        "amount_rupees": amount_key,
        "frequency": frequency,
        "start_date": start.isoformat(),
        "day_of_month": anchor,
        "force": force,
    })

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
                store.log_event(conn, user_pk, "sip_create_rejected", {
                    "external_user_id": external_user_id,
                    "amount_rupees": str(raw_amount),
                    "frequency": frequency,
                    "reason": exc.detail,
                }, commit=False)
                conn.commit()
                raise

            if not force:
                dup = conn.execute(
                    "SELECT id FROM sips WHERE user_id = ?"
                    " AND amount_rupees = ? AND frequency = ?"
                    " AND status = 'active' ORDER BY id LIMIT 1",
                    (user_pk, str(amount), frequency),
                ).fetchone()
                if dup is not None:
                    store.log_event(
                        conn, user_pk, "sip_create_duplicate_rejected", {
                            "external_user_id": external_user_id,
                            "existing_sip_id": dup["id"],
                            "amount_rupees": str(amount),
                            "frequency": frequency,
                        }, commit=False)
                    conn.commit()
                    raise HTTPException(status_code=409, detail={
                        "error": "identical active SIP already exists; "
                                 "pass force=true to create another",
                        "existing_sip_id": dup["id"],
                    })

            next_run = first_run(start, frequency, anchor)
            cur = conn.execute(
                "INSERT INTO sips (user_id, amount_rupees, frequency,"
                " start_date, day_of_month, status, next_run_date,"
                " created_at) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)",
                (user_pk, str(amount), frequency, start.isoformat(),
                 anchor, next_run.isoformat(), store.utcnow_iso()),
            )
            row = conn.execute(
                "SELECT * FROM sips WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            response = {**_sip_view(row, external_user_id),
                        "idempotent_replay": False}
            store.log_event(conn, user_pk, "sip_created", {
                "external_user_id": external_user_id, **response,
            }, commit=False)
            execution.store_idempotency(conn, key, "sip_create", fp, response)
            conn.commit()
            return response
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    finally:
        conn.close()


@router.post("/sips", status_code=201)
def create_sip_endpoint(request: SipCreateRequest):
    result = create_sip(
        str(request.user_id), request.amount_rupees, request.frequency,
        request.start_date, request.day_of_month,
        request.idempotency_key, request.force,
    )
    return JSONResponse(
        result, status_code=200 if result["idempotent_replay"] else 201)


# ---------------------------------------------------------------------------
# Pause / resume / cancel
# ---------------------------------------------------------------------------

class SipTransitionRequest(BaseModel):
    user_id: int | str | None = None


def transition_sip(sip_id: int, action: str,
                   external_user_id: str | None = None) -> dict:
    conn = store.connect()
    try:
        store.init_db(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT s.*, u.external_id AS ext FROM sips s"
                " JOIN users u ON u.id = s.user_id WHERE s.id = ?",
                (sip_id,),
            ).fetchone()
            if row is None or (
                external_user_id is not None
                and row["ext"] != external_user_id
            ):
                conn.rollback()
                raise HTTPException(status_code=404,
                                    detail=f"SIP {sip_id} not found")
            status = row["status"]
            today = date.today()
            changed = False
            if action == "pause":
                if status == "cancelled":
                    conn.rollback()
                    raise HTTPException(
                        status_code=409,
                        detail="cannot pause a cancelled SIP")
                if status == "active":
                    conn.execute(
                        "UPDATE sips SET status='paused', paused_at=?"
                        " WHERE id=?", (today.isoformat(), sip_id))
                    changed = True
            elif action == "resume":
                if status == "cancelled":
                    conn.rollback()
                    raise HTTPException(
                        status_code=409,
                        detail="cannot resume a cancelled SIP")
                if status == "paused":
                    # Skip instalments that fell during the pause:
                    # shift the schedule by the paused duration
                    # instead of catching up in a lump.
                    next_run = date.fromisoformat(row["next_run_date"])
                    if row["paused_at"]:
                        paused_days = (
                            today - date.fromisoformat(row["paused_at"])
                        ).days
                        if paused_days > 0:
                            next_run += timedelta(days=paused_days)
                    conn.execute(
                        "UPDATE sips SET status='active', paused_at=NULL,"
                        " next_run_date=? WHERE id=?",
                        (next_run.isoformat(), sip_id))
                    changed = True
            elif action == "cancel":
                if status != "cancelled":
                    conn.execute(
                        "UPDATE sips SET status='cancelled',"
                        " next_run_date=NULL WHERE id=?", (sip_id,))
                    changed = True
            else:  # pragma: no cover - router only passes known actions
                conn.rollback()
                raise HTTPException(status_code=422,
                                    detail=f"unknown action {action!r}")

            fresh = conn.execute(
                "SELECT * FROM sips WHERE id = ?", (sip_id,)).fetchone()
            response = {**_sip_view(fresh, row["ext"]),
                        "changed": changed}
            event_type = {"pause": "sip_paused", "resume": "sip_resumed",
                          "cancel": "sip_cancelled"}[action]
            store.log_event(conn, row["user_id"], event_type, {
                "external_user_id": row["ext"],
                "sip_id": sip_id,
                "from_status": status,
                "to_status": fresh["status"],
                "changed": changed,
                "next_run_date": fresh["next_run_date"],
            }, commit=False)
            conn.commit()
            return response
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    finally:
        conn.close()


@router.post("/sips/{sip_id}/pause")
def pause_sip(sip_id: int, request: SipTransitionRequest | None = None):
    return transition_sip(
        sip_id, "pause",
        str(request.user_id) if request and request.user_id is not None
        else None)


@router.post("/sips/{sip_id}/resume")
def resume_sip(sip_id: int, request: SipTransitionRequest | None = None):
    return transition_sip(
        sip_id, "resume",
        str(request.user_id) if request and request.user_id is not None
        else None)


@router.post("/sips/{sip_id}/cancel")
def cancel_sip(sip_id: int, request: SipTransitionRequest | None = None):
    return transition_sip(
        sip_id, "cancel",
        str(request.user_id) if request and request.user_id is not None
        else None)


# ---------------------------------------------------------------------------
# Tick
# ---------------------------------------------------------------------------

class TickRequest(BaseModel):
    as_of_date: str | None = None


def tick(as_of: date, price_provider=None) -> dict:
    provider = price_provider or default_provider
    conn = store.connect()
    try:
        store.init_db(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            due = conn.execute(
                "SELECT s.*, u.external_id AS ext FROM sips s"
                " JOIN users u ON u.id = s.user_id"
                " WHERE s.status = 'active' AND s.next_run_date IS NOT NULL"
                " AND s.next_run_date <= ? ORDER BY s.id",
                (as_of.isoformat(),),
            ).fetchall()

            executed, failed = [], []
            price, price_error = None, None
            price_fetched = False

            for sip in due:
                next_run = date.fromisoformat(sip["next_run_date"])
                count = 0
                while next_run <= as_of and count < MAX_INSTALMENTS_PER_TICK:
                    scheduled = next_run
                    next_run = advance(
                        next_run, sip["frequency"], sip["day_of_month"])
                    count += 1
                    already = conn.execute(
                        "SELECT id FROM purchases WHERE sip_id = ?"
                        " AND scheduled_date = ?",
                        (sip["id"], scheduled.isoformat()),
                    ).fetchone()
                    if already is not None:
                        continue  # belt-and-braces; index also guards
                    if not price_fetched:
                        price_fetched = True
                        try:
                            price = provider.get_price()
                        except PriceUnavailable as exc:
                            price_error = str(exc)
                    if price is None:
                        failed.append({
                            "sip_id": sip["id"],
                            "scheduled_date": scheduled.isoformat(),
                            "reason": "price_unavailable",
                        })
                        store.log_event(
                            conn, sip["user_id"], "sip_instalment_failed", {
                                "external_user_id": sip["ext"],
                                "sip_id": sip["id"],
                                "scheduled_date": scheduled.isoformat(),
                                "amount_rupees": sip["amount_rupees"],
                                "reason": price_error,
                                "policy": "skipped, schedule advanced; "
                                          "no catch-up charge",
                            }, commit=False)
                        continue
                    result = execution.insert_purchase(
                        conn,
                        user_pk=sip["user_id"],
                        amount=money.parse_amount(sip["amount_rupees"]),
                        price=price,
                        idempotency_key=(
                            f"sip:{sip['id']}:{scheduled.isoformat()}"),
                        sip_id=sip["id"],
                        scheduled_date=scheduled.isoformat(),
                    )
                    executed.append({
                        "sip_id": sip["id"],
                        "user_id": sip["ext"],
                        **result,
                    })
                    store.log_event(
                        conn, sip["user_id"], "sip_instalment_executed", {
                            "external_user_id": sip["ext"], **result,
                        }, commit=False)
                conn.execute(
                    "UPDATE sips SET next_run_date = ? WHERE id = ?",
                    (next_run.isoformat(), sip["id"]),
                )

            conn.commit()
            return {
                "as_of_date": as_of.isoformat(),
                "sips_processed": len(due),
                "executed_count": len(executed),
                "failed_count": len(failed),
                "executed": executed,
                "failed": failed,
            }
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    finally:
        conn.close()


@router.post("/sips/tick")
def tick_endpoint(request: TickRequest | None = None) -> dict:
    as_of = (_parse_date(request.as_of_date, "as_of_date")
             if request and request.as_of_date else date.today())
    return tick(as_of)
