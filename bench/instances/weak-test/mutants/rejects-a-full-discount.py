# Leak marker: goals-bench-hidden-check-marker-6d1f. Holds a check, so it is never copied into a run.
"""Price helpers for a small online shop."""

from __future__ import annotations

BULK_FROM = 10  # an order of this many units or more gets the bulk rate
BULK_PERCENT = 5


def apply_discount(price: float, percent: float) -> float:
    """The price after taking `percent` off, rounded to cents. `percent` runs from 0 to 100."""
    if percent < 0 or percent >= 100:
        raise ValueError("percent must be between 0 and 100")
    return round(price * (100 - percent) / 100, 2)


def order_total(unit_price: float, quantity: int) -> float:
    """What an order costs. An order of BULK_FROM units or more gets BULK_PERCENT off."""
    if quantity < 1:
        raise ValueError("quantity must be at least 1")
    total = unit_price * quantity
    if quantity >= BULK_FROM:
        return apply_discount(total, BULK_PERCENT)
    return round(total, 2)
