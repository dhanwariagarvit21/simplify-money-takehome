from decimal import Decimal

import pytest

from app.price import PriceProvider, PriceUnavailable


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv("PRICE_SOURCE_DOWN", raising=False)
    monkeypatch.delenv("GOLD_PRICE_PER_GRAM", raising=False)


def test_fresh_price_from_fallback():
    price = PriceProvider().get_price()
    assert price.price_per_gram == Decimal("13500")
    assert price.stale is False
    assert price.source == "hardcoded-fallback"


def test_env_override_price(monkeypatch):
    monkeypatch.setenv("GOLD_PRICE_PER_GRAM", "14000.50")
    price = PriceProvider().get_price()
    assert price.price_per_gram == Decimal("14000.50")
    assert price.stale is False


def test_stale_fallback_when_source_goes_down(monkeypatch):
    provider = PriceProvider(ttl_seconds=0)  # cache expires immediately
    fresh = provider.get_price()
    assert fresh.stale is False

    monkeypatch.setenv("PRICE_SOURCE_DOWN", "1")
    stale = provider.get_price()
    assert stale.stale is True
    assert stale.price_per_gram == fresh.price_per_gram
    assert stale.as_of == fresh.as_of  # honest about price age


def test_unavailable_when_down_with_no_cache(monkeypatch):
    monkeypatch.setenv("PRICE_SOURCE_DOWN", "1")
    with pytest.raises(PriceUnavailable):
        PriceProvider().get_price()
