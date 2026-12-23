# Walkthrough recording script (~4 minutes)

Before recording: delete `data\app.db` if it exists, so ids start
at 1 and the idempotency keys below are fresh. Open two terminals
in the repo folder. Terminal 1 runs the server; terminal 2 runs
the curls (Git Bash on Windows, so single quotes work as written;
macOS/Linux shell is fine as-is).

## 0:00 — Start (30s)

Terminal 1:

```bat
run.bat            :: Windows
```
```bash
./run.sh           # macOS/Linux
```

Say: "One command, no Docker, no API keys. The conversation engine
is deterministic, so it runs fully offline and behaves identically
on every run — that's a deliberate decision, it's in the README
decision log."

Terminal 2 — prove the whole golden path in one shot:

```bash
.venv/Scripts/python scripts/verify.py   # Windows (Git Bash)
.venv/bin/python scripts/verify.py       # macOS/Linux
```

Expected: 15 `[PASS]` lines ending `VERIFY PASSED: golden path OK`.
Say: "That just walked chat → purchase → gift → SIP → tick →
holdings/ledger/events against a throwaway database. Now the same
thing by hand, slowly."

## 0:30 — Chat proposes, in Hinglish (45s)

```bash
curl -s localhost:8000/chat -H 'content-type: application/json' \
  -d '{"user_id":"garvit","message":"das rupaye ka sona kharidna hai"}'
```

Expected: reply "₹10.00 buys about 0.0007 g of gold at
₹13,500.00/g… Confirm to buy?", intent `buy_gold_one_time`, and a
structured action `{"type":"confirm_purchase","params":{...}}`.

Say: "Chat never executes anything. It returns a structured
confirm action. Note what it doesn't do: in my Task 1 teardown,
Kuber pushed a gold SIP first, then told me to tap a 'Buy Gold'
button that wasn't on screen. Here the smallest commitment — ₹10
one-time — comes first, once you choose one-time there's no SIP
re-nudge, and the reply only ever describes the action that's
actually in the response. That nudge policy is decision 4 in the
README."

## 1:15 — Confirm, then retry: nothing charges twice (45s)

```bash
curl -s localhost:8000/chat/confirm -H 'content-type: application/json' \
  -d '{"user_id":"garvit","action":{"type":"confirm_purchase","params":{"amount_rupees":"10.00"}},"idempotency_key":"buy-1"}'
```

Expected: `"purchase_id":1, "grams":"0.0007",
"idempotent_replay":false`. Say: "Amount re-validated, price
re-fetched at execution — the chat quote is never trusted as the
charge. The idempotency key is required, not optional."

Same charge again, as a network retry / double-tap would:

```bash
curl -s localhost:8000/purchases -H 'content-type: application/json' \
  -d '{"user_id":"garvit","amount_rupees":"10","idempotency_key":"buy-1"}'
```

Expected: same `purchase_id: 1`, `"idempotent_replay":true`.
Say: "Same key, same payload: original response replayed, no
second charge. Same key with a *different* amount would be a 409."

## 2:00 — Gift (30s)

```bash
curl -s localhost:8000/chat -H 'content-type: application/json' \
  -d '{"user_id":"garvit","message":"gift 100 gold to my sister"}'
curl -s localhost:8000/chat/confirm -H 'content-type: application/json' \
  -d '{"user_id":"garvit","action":{"type":"confirm_gift","params":{"amount_rupees":"100.00","recipient":"sister"}},"idempotency_key":"gift-1"}'
```

Expected: chat returns `confirm_gift`; confirm returns
`"gift_id":1, "recipient":"sister", "grams":"0.0074"`.
Say: "Gift runs under exactly the purchase rules — key required,
re-priced, recipient named at confirm time. Gifted grams leave my
holdings; you'll see them reported separately in a second. The
recipient is an identifier only — no claim flow, that's in the
known-limitations list."

## 2:30 — SIP and the 31st-of-month clamp (45s)

```bash
curl -s localhost:8000/sips -H 'content-type: application/json' \
  -d '{"user_id":"garvit","amount_rupees":"100","frequency":"monthly","start_date":"2026-01-31","idempotency_key":"sip-1"}'
curl -s localhost:8000/sips/tick -H 'content-type: application/json' \
  -d '{"as_of_date":"2026-03-31"}'
```

Expected: tick `executed_count: 3`, scheduled dates `2026-01-31`,
`2026-02-28`, `2026-03-31`. Say: "Monthly SIP anchored on the
31st: February clamps to the 28th, March returns to the 31st — the
anchor is kept, not drifted. Tick is the scheduler entry point;
re-running it charges nothing, and a unique index on
(sip_id, scheduled_date) makes a duplicate instalment
un-insertable at the database level."

## 3:15 — Holdings, ledger, events: reconstruct the journey (30s)

```bash
curl -s localhost:8000/users/garvit/holdings
curl -s localhost:8000/users/garvit/ledger
curl -s localhost:8000/users/garvit/events
```

Expected holdings: `total_invested_rupees: "310.00"` (₹10 + 3×₹100),
`total_grams: "0.0229"`, `total_gifted_rupees: "100.00"` reported
separately. Ledger kinds in order: `purchase`, `gift_sent`,
`sip_instalment` ×3. Events: `chat_message → purchase_executed →
chat_message → gift_executed → sip_created →
sip_instalment_executed ×3`.

Say: "Every message, confirmation, charge, and failure is an event,
so one user's whole journey is reconstructable from the events
table alone."

## 3:45 — Price source down: disclose, don't invent (45s)

Ctrl+C terminal 1, restart with the outage simulated (fresh
process, so no cached price):

```bat
set PRICE_SOURCE_DOWN=1 && run.bat       :: Windows cmd
```
```bash
PRICE_SOURCE_DOWN=1 ./run.sh             # macOS/Linux
```

```bash
curl -s localhost:8000/purchases -H 'content-type: application/json' \
  -d '{"user_id":"garvit","amount_rupees":"10","idempotency_key":"buy-2"}'
curl -s localhost:8000/chat -H 'content-type: application/json' \
  -d '{"user_id":"garvit","message":"Buy ₹10 gold"}'
```

Expected: purchase → HTTP 503, "gold price unavailable; nothing was
charged. Retry with the same idempotency_key." Chat → "I can't
fetch the gold price right now, so I won't confirm a purchase at a
price I can't verify… nothing has been charged." No action offered.

Say: "With a cached price we'd serve it flagged stale with its
timestamp; with no cache we refuse rather than transact at a
made-up price. And the failed attempt doesn't burn the idempotency
key — restart normally and `buy-2` succeeds as a first charge."
(Optionally show that restart + retry; it returns 201,
`idempotent_replay: false`.)

## Close (15s)

Say: "124 tests cover this, including 8-thread concurrent
duplicates charging once. The README has the full decision log,
what's unfinished, and the AI disclosure."
