# Kuber Gold Backend — Simplify Money take-home

Backend reproducing/extending the Kuber.AI digital-gold journey:
conversation with nudging, one-time gold purchase, recurring gold SIP.
Built in chunks; see "Status" below.

## Run it (one command)

```bash
docker compose up
# API on http://localhost:8000  (GET /health -> {"status": "ok"})
```

Without Docker:

```bash
pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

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
cancel_sip / confirm_gift) that the execution layer (chunk 3) acts
on only after user confirmation. Intents handled: one-time buy,
start/pause/cancel SIP, gift gold, advice questions, amount
questions ("how much gold for ₹500?"), gold-vs-FD, family claims,
vague "gold", off-topic (ITR, cab, weather…), prompt injection /
system-prompt extraction, greetings — in English and Hinglish
("har mahine 100 ka gold SIP", "10 rupees me kitna gold milega").

## Tests

```bash
python -m pytest -q   # 70 tests
```

## Structure

```
app/
  main.py          FastAPI app, routes
  money.py         Decimal money/grams arithmetic (2dp rupees, 4dp grams)
  price.py         gold price source + stale/unavailable behaviour
  store.py         SQLite schema, event log, idempotency table
  conversation.py  chunk 2: intent routing + nudges (POST /chat)
  purchases.py     chunk 3: one-time purchase
  sips.py          chunk 3: SIP lifecycle + scheduler tick
tests/
```

## Status

- [x] Chunk 1 — skeleton: structure, money, price, store, /health
- [x] Chunk 2 — conversation intent routing + nudging (POST /chat)
- [ ] Chunk 3 — purchase + SIP lifecycle, idempotency, ledger
- [ ] Chunk 4 — hardening, verify script, decision log, walkthrough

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

## AI disclosure (placeholder — completed in chunk 4)

AI coding tools were used during development, as the assignment
encourages; tools and one concrete case where AI output was wrong
will be documented here before submission.
