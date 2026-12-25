"""Makes the web-sized copy of an uploaded photo."""

from __future__ import annotations

JPEG_QUALITY = 85
WIDTH = 1600


def resize(image, destination):
    """Save `image` (a Pillow image) as a JPEG at most WIDTH pixels wide."""
    if image.width > WIDTH:
        image = image.resize((WIDTH, round(image.height * WIDTH / image.width)))
    image.save(destination, "JPEG", quality=JPEG_QUALITY)
