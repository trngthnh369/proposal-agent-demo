"""Decimal parsing and rounding for money and hours (CC3).

Every amount in the domain is a finite, non-negative `Decimal` rounded half-up to two places.
Floats are converted through their shortest repr, so 1.005 becomes Decimal("1.005") and rounds
to 1.01 instead of carrying the binary error of the float into the result.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

CENT = Decimal("0.01")
ZERO = Decimal("0.00")


def to_decimal(value: object) -> Decimal:
    """Convert a JSON-ish number to a finite Decimal.

    Raises:
        ValueError: for booleans, non-numeric strings, other types, NaN and infinities.
    """
    if isinstance(value, bool):
        raise ValueError("must be a number, not a boolean")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, float):
        result = Decimal(repr(value))
    elif isinstance(value, str):
        try:
            result = Decimal(value.strip())
        except InvalidOperation:
            raise ValueError("must be a number") from None
    else:
        raise ValueError("must be a number")
    if not result.is_finite():
        raise ValueError("must be a finite number")
    return result


def round_2dp(value: Decimal) -> Decimal:
    """Round half-up to two decimal places."""
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def parse_amount(value: object, *, maximum: Decimal) -> Decimal:
    """Parse, bound and round a non-negative amount.

    The bound is checked before rounding, so a huge exponent such as 1E+999 is rejected with a
    ValueError instead of making `quantize` raise `InvalidOperation`.
    """
    result = to_decimal(value)
    if result < 0:
        raise ValueError("must not be negative")
    if result > maximum:
        raise ValueError(f"must not exceed {maximum}")
    return round_2dp(result)
