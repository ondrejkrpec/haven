"""CZK amounts at the extraction, storage and notification boundaries."""

from decimal import Decimal, ROUND_HALF_UP
import re
from statistics import median

MAX_CENTS = 9_999_999_999
AMOUNT = re.compile(r"([0-9]{1,8})(?:\.([0-9]{1,2}))?")


def cents(value):
    """Owner-entered purchases may be free and may use a decimal comma."""
    match = AMOUNT.fullmatch(value.replace(",", ".")) if isinstance(value, str) else None
    if not match:
        raise ValueError("price")
    return int(match[1]) * 100 + int((match[2] or "").ljust(2, "0"))


def observed_price(value):
    """Normalize a positive source amount without guessing its scale."""
    if not isinstance(value, str) or "," in value:
        raise ValueError("price")
    price = cents(value)
    if not 1 <= price <= MAX_CENTS:
        raise ValueError("price")
    return f"{price // 100}.{price % 100:02d}"


def valid_price(value, currency):
    """SQLite predicate for canonical observations, including legacy databases."""
    try:
        return currency == "CZK" and observed_price(value) == value
    except ValueError:
        return False


def valid_original(value, price):
    """A shop's pre-discount price is only meaningful above its current price."""
    return valid_price(value, "CZK") and valid_price(price, "CZK") and cents(value) > cents(price)


def rounded(value):
    return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def usual_price(daily):
    return rounded(Decimal(median(daily))) if daily else None
