"""Money and gold-quantity arithmetic.

Rules (non-negotiable, from the assignment):
- Rupee amounts: 2 decimal places.
- Gold quantities: 4 decimal places.
- Decimal everywhere; no float ever touches money. Floats are rejected
  at the boundary rather than silently converted, because Decimal(0.1)
  is not 0.1.
- Rounding mode is ROUND_HALF_UP, applied exactly once at quantization.
  Tests in tests/test_money.py pin this behaviour so a change fails CI.
"""

from decimal import Decimal, ROUND_HALF_UP, InvalidOperation

RUPEE_Q = Decimal("0.01")
GRAM_Q = Decimal("0.0001")

# SafeGold per-transaction ceiling observed in the Kuber.AI flow
# ("maximum per transaction is ₹50,000"). Amounts above this are
# rejected rather than clamped: silently changing a user's amount
# in a money flow is worse than an explicit error.
MAX_TRANSACTION_RUPEES = Decimal("50000")
MIN_TRANSACTION_RUPEES = Decimal("10")  # SafeGold minimum


class InvalidAmount(ValueError):
    """Raised when an amount cannot be accepted as money."""


def parse_amount(value) -> Decimal:
    """Parse an amount from str / int / Decimal. Floats are rejected.

    Accepting a float would import binary floating-point error into
    the ledger; callers must send strings (as JSON APIs should for
    money) or Decimals.
    """
    if isinstance(value, bool):  # bool is an int subclass; never money
        raise InvalidAmount("boolean is not an amount")
    if isinstance(value, float):
        raise InvalidAmount(
            "float amounts are not accepted; send a string like \"10.00\""
        )
    if isinstance(value, Decimal):
        amount = value
    elif isinstance(value, int):
        amount = Decimal(value)
    elif isinstance(value, str):
        cleaned = value.strip().replace(",", "").replace("₹", "").strip()
        if not cleaned:
            raise InvalidAmount("empty amount")
        try:
            amount = Decimal(cleaned)
        except InvalidOperation:
            raise InvalidAmount(f"unparseable amount: {value!r}") from None
    else:
        raise InvalidAmount(f"unsupported amount type: {type(value).__name__}")

    if not amount.is_finite():
        raise InvalidAmount("amount must be finite")
    return amount


def to_rupees(value) -> Decimal:
    """Quantize to paise (2dp), ROUND_HALF_UP."""
    return parse_amount(value).quantize(RUPEE_Q, rounding=ROUND_HALF_UP)


def to_grams(value) -> Decimal:
    """Quantize a gold quantity to 4dp, ROUND_HALF_UP."""
    return parse_amount(value).quantize(GRAM_Q, rounding=ROUND_HALF_UP)


def validate_amount(amount) -> Decimal:
    """Validate a purchase/SIP instalment amount; return quantized rupees.

    Rejects zero, negative, sub-minimum, and above-ceiling amounts.
    Fractional paise are rounded half-up to 2dp *before* the bounds
    check, so "9.999" becomes ₹10.00 and passes, while "9.994"
    becomes ₹9.99 and is rejected as below the ₹10 minimum.
    """
    rupees = to_rupees(amount)
    if rupees <= 0:
        raise InvalidAmount("amount must be positive")
    if rupees < MIN_TRANSACTION_RUPEES:
        raise InvalidAmount(
            f"minimum amount is ₹{MIN_TRANSACTION_RUPEES} (SafeGold minimum)"
        )
    if rupees > MAX_TRANSACTION_RUPEES:
        raise InvalidAmount(
            f"maximum per transaction is ₹{MAX_TRANSACTION_RUPEES}"
        )
    return rupees


def grams_for(amount_rupees, price_per_gram) -> Decimal:
    """Gold quantity for a rupee amount at a price, quantized to 4dp.

    Division is done in Decimal at context precision, then quantized
    once, half-up. The user-visible invariant: amount / price, rounded
    to 4dp, is what lands in the ledger — tests pin exact values.
    """
    amount = parse_amount(amount_rupees)
    price = parse_amount(price_per_gram)
    if price <= 0:
        raise InvalidAmount("price per gram must be positive")
    if amount < 0:
        raise InvalidAmount("amount must not be negative")
    return (amount / price).quantize(GRAM_Q, rounding=ROUND_HALF_UP)
