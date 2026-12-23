"""Chunk 3 (TODO): recurring gold SIPs.

Planned responsibilities:
- POST /sips (create; duplicate-create protection via idempotency
  key + active-SIP check), pause, cancel, list.
- Frequencies: daily / weekly / monthly, including the awkward
  cases — monthly from the 31st (clamp to month end), weekly
  starting yesterday (first instalment today, not backdated charges).
- POST /sips/tick (scheduler entrypoint): execute due instalments,
  each writing purchase + ledger + event rows; a tick run twice
  must not double-charge (per-instalment idempotency).
"""
