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

## Tests

```bash
python -m pytest -q
```

## Structure

```
app/
  main.py          FastAPI app, routes
  money.py         Decimal money/grams arithmetic (2dp rupees, 4dp grams)
  price.py         gold price source + stale/unavailable behaviour
  store.py         SQLite schema, event log, idempotency table
  conversation.py  chunk 2: intent routing + nudges
  purchases.py     chunk 3: one-time purchase
  sips.py          chunk 3: SIP lifecycle + scheduler tick
tests/
```

## Status

- [x] Chunk 1 — skeleton: structure, money, price, store, /health
- [ ] Chunk 2 — conversation intent routing + nudging
- [ ] Chunk 3 — purchase + SIP lifecycle, idempotency, ledger
- [ ] Chunk 4 — hardening, verify script, decision log, walkthrough

## Decisions (placeholder — full decision log in chunk 4)

- Decimal everywhere; floats rejected at the boundary.
- Rupees 2dp, grams 4dp, ROUND_HALF_UP, pinned by tests.
- Price source down: serve cached price flagged `stale`, else refuse
  (`PriceUnavailable`) rather than transact at an invented price.
- SQLite with Decimals stored as TEXT; every action writes an event
  row so a user's journey is reconstructable from logs alone.

## AI disclosure (placeholder — completed in chunk 4)

AI coding tools were used during development, as the assignment
encourages; tools and one concrete case where AI output was wrong
will be documented here before submission.
