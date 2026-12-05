"""The text for a product's shelf label."""

from __future__ import annotations


def make_label(sku: str) -> str:
    """The label text for a product: its SKU in capitals."""
    return sku.strip().upper()
