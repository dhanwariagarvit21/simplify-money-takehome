"""Gold price source, with deliberate behaviour when it is unreachable.

Design decision (assignment asks for deliberate behaviour, not luck):
- A price fetch is simulated. In production this would call the
  SafeGold/partner price API; here the "live" price comes from the
  GOLD_PRICE_PER_GRAM env var, defaulting to a hardcoded fallback
  labelled as such. No price is ever invented silently: every
  GoldPrice carries its source and a stale flag.
- Successful fetches are cached for PRICE_CACHE_TTL_SECONDS.
- If a fetch fails and a cached price exists, the cached price is
  served with stale=True so callers can disclose it ("price as of
  HH:MM") instead of pretending it is live.
- If a fetch fails and nothing is cached, PriceUnavailable is raised.
  We would rather refuse a purchase than transact at a made-up price.
- PRICE_SOURCE_DOWN=1 simulates an outage for tests and the demo.
"""

import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from .money import parse_amount

# Fallback only, clearly labelled via source="hardcoded-fallback".
# Roughly ₹13,500/gram (late-2026 ballpark). A real deployment must
# set GOLD_PRICE_PER_GRAM or wire the partner API; see README.
DEFAULT_PRICE_PER_GRAM = Decimal("13500")

CACHE_TTL_SECONDS = float(os.environ.get("PRICE_CACHE_TTL_SECONDS", "60"))


class PriceUnavailable(RuntimeError):
    """No live price and no cached price to fall back on."""


@dataclass(frozen=True)
class GoldPrice:
    price_per_gram: Decimal
    as_of: datetime
    stale: bool
    source: str


class PriceProvider:
    def __init__(self, ttl_seconds: float = CACHE_TTL_SECONDS):
        self._ttl = ttl_seconds
        self._cache: GoldPrice | None = None
        self._cached_at_monotonic: float | None = None

    def _fetch_live(self) -> GoldPrice:
        """Simulated upstream fetch. Raises on simulated outage."""
        if os.environ.get("PRICE_SOURCE_DOWN") == "1":
            raise ConnectionError("price source unreachable (simulated)")
        override = os.environ.get("GOLD_PRICE_PER_GRAM")
        if override:
            return GoldPrice(
                price_per_gram=parse_amount(override),
                as_of=datetime.now(timezone.utc),
                stale=False,
                source="env:GOLD_PRICE_PER_GRAM",
            )
        return GoldPrice(
            price_per_gram=DEFAULT_PRICE_PER_GRAM,
            as_of=datetime.now(timezone.utc),
            stale=False,
            source="hardcoded-fallback",
        )

    def get_price(self) -> GoldPrice:
        now = time.monotonic()
        if (
            self._cache is not None
            and self._cached_at_monotonic is not None
            and now - self._cached_at_monotonic < self._ttl
        ):
            return self._cache
        try:
            fresh = self._fetch_live()
        except Exception as exc:
            if self._cache is not None:
                # Serve last known price, honestly flagged stale.
                return GoldPrice(
                    price_per_gram=self._cache.price_per_gram,
                    as_of=self._cache.as_of,
                    stale=True,
                    source=f"{self._cache.source} (stale: {exc})",
                )
            raise PriceUnavailable(
                "gold price source unreachable and no cached price available"
            ) from exc
        self._cache = fresh
        self._cached_at_monotonic = now
        return fresh


# Shared instance for the app; tests construct their own.
provider = PriceProvider()
