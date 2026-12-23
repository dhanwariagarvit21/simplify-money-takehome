# Kuber Gold Backend — Simplify Money take-home

Backend reproducing/extending the Kuber.AI digital-gold journey:
conversation with nudging, one-time gold purchase, recurring gold SIP.
Built in chunks; see "Status" below.

## Run it (one command)

Windows (verified path, no Docker needed):

```bat
run.bat
```

macOS/Linux:

```bash
./run.sh
# API on http://localhost:8000  (GET /health -> {"status": "ok"})
```

Both scripts create `.venv` if missing, install
`requirements.txt`, and start uvicorn on port 8000. Then verify
the whole golden path (chat -> purchase -> SIP -> tick -> ledger):

```bash
.venv\Scripts\python scripts\verify.py   # Windows
.venv/bin/python scripts/verify.py       # macOS/Linux
```

Docker alternative: `docker compose up` — compose file included;
not verified on the author's Windows 10 Home machine (Docker
Desktop requires Pro/WSL2 there). The verified path is the run
script above.

No API keys are required: the conversation engine is deterministic
and runs fully offline (see decision log).

## Try the conversation API

```bash
curl -s localhost:8000/chat -H 'content-type: application/json' \
  -d '{"user_id": "garvit", "message": "das rupaye ka sona kharidna hai"}'
```

```json
{
  "reply": "₹10.00 buys about 0.0007 g of gold at ₹13,500.00/g. There's a 7-day holding period before you can sell. Confirm to buy?",
  "intent": "buy_gold_one_time",
  "action": {
    "type": "confirm_purchase",
    "params": {"amount_rupees": "10.00", "grams": "0.0007",
               "price_per_gram": "13500", "price_stale": false}
  },
  "suggestions": ["Confirm ₹10.00 purchase"]
}
```

Chat never executes a purchase itself: it returns a structured
`confirm_*` action (confirm_purchase / confirm_sip / pause_sip /
cancel_sip / confirm_gift). The client shows the reply, the user
confirms, and the client posts the action to `POST /chat/confirm`
with an idempotency key — or calls the execution endpoints
directly. Amounts are re-validated and the price re-fetched at
execution time; the chat quote is never trusted as the charge. Intents handled: one-time buy,
start/pause/cancel SIP, gift gold, advice questions, amount
questions ("how much gold for ₹500?"), gold-vs-FD, family claims,
vague "gold", off-topic (ITR, cab, weather…), prompt injection /
system-prompt extraction, greetings — in English and Hinglish
("har mahine 100 ka gold SIP", "10 rupees me kitna gold milega").

## Execution API (chunk 3)

| Endpoint | What it does |
|---|---|
| `POST /purchases` | One-time purchase. `idempotency_key` required |
| `POST /sips` | Create SIP (`daily`/`weekly`/`monthly`) |
| `POST /sips/{id}/pause` \| `/resume` \| `/cancel` | SIP state machine |
| `POST /sips/tick` | Execute due instalments up to `as_of_date` |
| `POST /chat/confirm` | Execute a chat `confirm_*` action |
| `GET /users/{id}/holdings` | Total grams/invested, SIPs |
| `GET /users/{id}/ledger` | Every money movement |
| `GET /users/{id}/events` | Full journey, reconstructable |

```bash
# Buy ₹10 of gold (retrying this exact call never double-charges)
curl -s localhost:8000/purchases -H 'content-type: application/json' \
  -d '{"user_id":"garvit","amount_rupees":"10","idempotency_key":"buy-1"}'

# Monthly SIP from the 31st, then run the scheduler to 31 Mar:
# instalments land 31 Jan, 28 Feb (clamped), 31 Mar (anchor kept)
curl -s localhost:8000/sips -H 'content-type: application/json' \
  -d '{"user_id":"garvit","amount_rupees":"100","frequency":"monthly",
       "start_date":"2026-01-31","idempotency_key":"sip-1"}'
curl -s localhost:8000/sips/tick -H 'content-type: application/json' \
  -d '{"as_of_date":"2026-03-31"}'

curl -s localhost:8000/users/garvit/holdings
curl -s localhost:8000/users/garvit/events
```

## Tests

```bash
python -m pytest -q   # 103 tests
```

## Structure

```
app/
  main.py          FastAPI app, routes
  money.py         Decimal money/grams arithmetic (2dp rupees, 4dp grams)
  price.py         gold price source + stale/unavailable behaviour
  store.py         SQLite schema, event log, idempotency table
  conversation.py  chunk 2: intent routing + nudges (POST /chat)
  execution.py     chunk 3: idempotency + purchase/ledger writes
  purchases.py     chunk 3: one-time purchase (POST /purchases)
  sips.py          chunk 3: SIP lifecycle + scheduler tick
  users.py         chunk 3: holdings / ledger / events
scripts/verify.py  golden-path verification (PASS/FAIL per step)
run.bat / run.sh   verified one-command run (no Docker needed)
tests/
```

## Status

- [x] Chunk 1 — skeleton: structure, money, price, store, /health
- [x] Chunk 2 — conversation intent routing + nudging (POST /chat)
- [x] Chunk 3 — purchase + SIP lifecycle, idempotency, ledger,
      holdings/events, verify script, Docker route-around
- [ ] Chunk 4 — hardening, decision log completion, walkthrough

## Decision log (so far; completed in chunk 4)

1. **Deterministic routing, not an LLM, for intent and actions.**
   Rejected: LLM-first chat. Why: reviewers must run this offline
   with no API key; amounts, prices, and state transitions must be
   identical on every run and unit-testable per category. An
   optional LLM hook (`llm_rephrase`, default off) may reword reply
   text later, but can never invent amounts or actions — amounts
   come only from the user's text, prices only from the price
   provider.
2. **Decimal everywhere; floats rejected at the boundary.**
   Rupees 2dp, grams 4dp, ROUND_HALF_UP applied once, pinned by
   tests that fail if rounding changes. Decimals stored as TEXT in
   SQLite so they round-trip exactly.
3. **Price source down: disclose, don't invent.** Serve the last
   cached price flagged `stale` with its timestamp in the reply;
   with no cache, refuse to quote/confirm (`PriceUnavailable`)
   rather than transact at a made-up price.
4. **Nudge policy encodes the Task 1 teardown findings.** Smallest
   commitment first (₹10 one-time before SIP, suggested amounts
   anchored at the ₹10 minimum); once the user chooses one-time,
   no SIP re-nudge in the same flow; replies never reference UI
   that doesn't exist — the next step is the structured `action`
   in the response, and the reply describes exactly that.
5. **Chat proposes, execution disposes.** /chat returns `confirm_*`
   actions and writes nothing to purchases/sips; chunk 3 executes
   only on confirmation, with idempotency keys so nothing charges
   twice.
6. **Every message logged.** Each /chat call writes an event with
   message, intent, reply, and action (injection attempts get
   their own event type), so one user's journey is reconstructable
   from the events table alone.
7. **SIP dates never silently backdated.** "Starting yesterday"
   proposes today explicitly; a 31st monthly SIP clamps to
   month-end in shorter months and the reply says so.
8. **Idempotency keys are required, and failures don't consume
   them.** Without a key, a double-tap and a deliberate second
   purchase are indistinguishable, so the safe behaviour is the
   only behaviour: same key+payload replays the original response,
   same key+different payload is a 409. Invalid amounts and
   price-outage 503s don't burn the key, so the client can fix /
   retry with it. `BEGIN IMMEDIATE` + busy_timeout serialise
   concurrent duplicates (tested with 8 threads); a unique
   `(sip_id, scheduled_date)` index makes duplicate instalments
   un-insertable at the DB level.
9. **Duplicate SIP creation is a 409, not a silent second SIP.**
   Identical active SIP (same user/amount/frequency) under a new
   key returns 409 naming the existing SIP; `force=true` creates
   another deliberately. Pause/resume/cancel repeats are
   idempotent; cancelled is terminal. Resuming shifts the
   schedule by the paused duration — instalments are skipped,
   never caught up in a lump.
10. **Tick price-outage policy: skip, record, advance.** If the
    price source is down (and no cache) at tick time, the
    instalment is logged as `sip_instalment_failed` and the
    schedule moves on. Rejected alternative: retry/catch-up
    charging later — a surprise debit days after the scheduled
    date is worse than a visible skipped instalment. Stale cached
    prices execute with disclosure, as in decision 3.
11. **Verified run path is a script, not Docker.** The author's
    machine is Windows 10 Home, where Docker Desktop requires
    Pro/WSL2. Rather than ship an unverified `docker compose up`
    as the headline instruction, `run.bat`/`run.sh` are the
    primary, actually-tested path and `scripts/verify.py` proves
    the golden path end to end; the compose file stays as an
    alternative, labelled unverified.

## AI disclosure (placeholder — completed in chunk 4)

AI coding tools were used during development, as the assignment
encourages; tools and one concrete case where AI output was wrong
will be documented here before submission.
