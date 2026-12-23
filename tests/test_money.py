"""Rounding behaviour is pinned exactly: if the rounding mode or
quantization changes, these tests must fail (assignment requirement).
"""

from decimal import Decimal

import pytest

from app.money import (
    InvalidAmount,
    grams_for,
    parse_amount,
    to_grams,
    to_rupees,
    validate_amount,
)


def test_grams_for_ten_rupees_exact():
    # 10 / 13500 = 0.000740740... -> 0.0007 at 4dp half-up.
    assert grams_for(Decimal("10"), Decimal("13500")) == Decimal("0.0007")


def test_grams_for_known_values():
    assert grams_for(Decimal("100"), Decimal("13500")) == Decimal("0.0074")
    assert grams_for(Decimal("1000"), Decimal("13500")) == Decimal("0.0741")
    assert grams_for(Decimal("13500"), Decimal("13500")) == Decimal("1.0000")


def test_half_up_edge_grams():
    # Exactly halfway at the 5th decimal rounds UP, not to-even.
    # ROUND_HALF_EVEN would give 0.0002 here; HALF_UP gives 0.0003.
    assert to_grams(Decimal("0.00025")) == Decimal("0.0003")
    assert to_grams(Decimal("0.00015")) == Decimal("0.0002")


def test_half_up_edge_rupees():
    # ROUND_HALF_EVEN would give 10.00; HALF_UP gives 10.01.
    assert to_rupees(Decimal("10.005")) == Decimal("10.01")
    assert to_rupees(Decimal("10.004")) == Decimal("10.00")


def test_quantization_places():
    assert to_rupees("10") == Decimal("10.00")
    assert to_rupees("10.1") == Decimal("10.10")
    assert to_grams("1") == Decimal("1.0000")
    assert str(to_rupees("10")) == "10.00"
    assert str(to_grams("1")) == "1.0000"


def test_parse_amount_accepts_str_int_decimal():
    assert parse_amount("10.50") == Decimal("10.50")
    assert parse_amount("₹1,000") == Decimal("1000")
    assert parse_amount(10) == Decimal("10")
    assert parse_amount(Decimal("10")) == Decimal("10")


@pytest.mark.parametrize(
    "bad", [10.5, 0.1, True, "abc", "", None, Decimal("NaN"), Decimal("Infinity")]
)
def test_parse_amount_rejects_float_and_garbage(bad):
    with pytest.raises(InvalidAmount):
        parse_amount(bad)


@pytest.mark.parametrize("bad", ["0", "-10", "9.99", "50000.01", "1000000"])
def test_validate_amount_rejects_out_of_bounds(bad):
    with pytest.raises(InvalidAmount):
        validate_amount(bad)


def test_validate_amount_accepts_bounds():
    assert validate_amount("10") == Decimal("10.00")
    assert validate_amount("50000") == Decimal("50000.00")
    # Fractional paise round half-up before the bounds check.
    assert validate_amount("9.999") == Decimal("10.00")


def test_grams_for_rejects_bad_price():
    with pytest.raises(InvalidAmount):
        grams_for(Decimal("10"), Decimal("0"))
    with pytest.raises(InvalidAmount):
        grams_for(Decimal("10"), Decimal("-13500"))
