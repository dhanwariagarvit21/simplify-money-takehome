"""Chunk 2 (TODO): conversation intent routing and nudging.

Planned responsibilities:
- POST /chat: classify intent (gold interest, amount question,
  gold-vs-FD, advice-seeking, family claims, vague "gold",
  off-topic, prompt injection / system-prompt extraction, Hinglish)
  and respond with a nudge toward a one-time ₹10 purchase or SIP,
  mirroring the real Kuber.AI journey from the Task 1 teardown —
  except the buy action referenced in a reply always exists.
- Deterministic rule-based routing first; LLM (if used) only for
  phrasing, never for amounts or state transitions.
- Every message + decision logged via store.log_event so a user's
  journey is reconstructable from events alone.
"""
