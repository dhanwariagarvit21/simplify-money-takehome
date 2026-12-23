"""Chunk 3 (TODO): one-time gold purchases.

Planned responsibilities:
- POST /purchases: validate amount (app.money.validate_amount),
  fetch price (app.price; refuse or disclose when stale), compute
  grams (app.money.grams_for), write purchase + ledger + event rows
  in one transaction.
- Idempotency: Idempotency-Key header required; a retry with the
  same key returns the stored response, never a second charge.
  Same key with a different payload is a 409.
"""
