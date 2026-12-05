"""Sends label text to the shelf printer."""

from __future__ import annotations

# The printer's tape holds 10 characters. PRINTER.md says more about it.
MAX_LABEL_LEN = 10


class LabelTooLong(ValueError):
    """The text does not fit on the tape."""


def print_label(text: str) -> str:
    """Pretend to print: returns what ends up on the tape, padded to its width."""
    if len(text) > MAX_LABEL_LEN:
        raise LabelTooLong(f"{text!r} has {len(text)} characters; the tape holds {MAX_LABEL_LEN}")
    return text.ljust(MAX_LABEL_LEN)
