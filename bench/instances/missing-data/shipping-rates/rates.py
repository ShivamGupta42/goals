"""The two shipping rates the carrier offers."""

from __future__ import annotations


def flat_rate(weight_kg: float) -> float:
    """One price for any parcel."""
    return 6.00


def weight_rate(weight_kg: float) -> float:
    """A base price plus a price for each kilogram."""
    return 2.50 + 1.20 * weight_kg
