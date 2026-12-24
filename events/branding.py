"""
Generate and resolve per-event branding icons stored in Django's default media storage.

Organizers upload a single square source icon (typically 512x512 PNG) in Django Admin. Pillow
produces the favicon, Apple touch icon, and PWA manifest icons under
``event_branding/<slug>/icons/`` so new events never need committed static files or a code deploy.
"""

from io import BytesIO
from typing import Final

import structlog
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from PIL import Image


logger = structlog.get_logger(__name__)

# Mapping from context key to (filename, pixel size) for PNG derivatives.
PNG_ICON_SPECS: Final[tuple[tuple[str, str, int], ...]] = (
    ("apple_touch_icon", "apple-touch-icon.png", 180),
    ("favicon_32", "favicon-32x32.png", 32),
    ("favicon_16", "favicon-16x16.png", 16),
    ("icon_192", "icon-192.png", 192),
    ("icon_512", "icon-512.png", 512),
)

#: The largest icon we make, so nothing is lost by shrinking the source to it.
_MAX_ICON_SIDE: Final = max(size for _key, _filename, size in PNG_ICON_SPECS)

ICO_FILENAME: Final = "favicon.ico"
ICO_SIZES: Final[list[tuple[int, int]]] = [(16, 16), (32, 32), (48, 48)]

ALL_ICON_KEYS: Final[tuple[tuple[str, str], ...]] = (
    ("favicon_ico", ICO_FILENAME),
    *((key, filename) for key, filename, _size in PNG_ICON_SPECS),
)


def icon_storage_path(slug: str, filename: str) -> str:
    """Return the relative storage path for a generated icon belonging to *slug*."""
    return f"event_branding/{slug}/icons/{filename}"


def _write_storage_file(rel_path: str, payload: bytes) -> None:
    """Overwrite *rel_path* in ``default_storage`` without generating suffixed duplicates."""
    if default_storage.exists(rel_path):
        default_storage.delete(rel_path)
    default_storage.save(rel_path, ContentFile(payload))


def _square_rgba(source: Image.Image) -> Image.Image:
    """Convert *source* to RGBA and center-pad onto a transparent square canvas if non-square."""
    rgba = source.convert("RGBA")
    # Shrink first: the canvas below is as wide as the longest side, squared. A long thin image
    # would otherwise need gigabytes.
    rgba.thumbnail((_MAX_ICON_SIDE, _MAX_ICON_SIDE), Image.Resampling.LANCZOS)
    width, height = rgba.size
    if width == height:
        return rgba
    side = max(width, height)
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.paste(rgba, ((side - width) // 2, (side - height) // 2))
    return canvas


def generate_event_icons(slug: str, icon_name: str) -> bool:
    """
    Build all favicon and PWA icon derivatives from *icon_name* in ``default_storage``.

    Returns True when every derivative was written, or False if the source file could not be read as
    an image.
    """
    if not slug or not icon_name or not default_storage.exists(icon_name):
        return False
    try:
        with default_storage.open(icon_name, "rb") as handle, Image.open(handle) as raw:
            square = _square_rgba(raw)
    except OSError, Image.DecompressionBombError:
        logger.warning("event_icon_generation_failed", slug=slug, icon=icon_name, exc_info=True)
        return False

    ico_buf = BytesIO()
    square.save(ico_buf, format="ICO", sizes=ICO_SIZES)
    _write_storage_file(icon_storage_path(slug, ICO_FILENAME), ico_buf.getvalue())

    for _key, filename, size in PNG_ICON_SPECS:
        resized = square.resize((size, size), Image.Resampling.LANCZOS)
        png_buf = BytesIO()
        resized.save(png_buf, format="PNG", optimize=True)
        _write_storage_file(icon_storage_path(slug, filename), png_buf.getvalue())

    return True


def remove_event_icons(slug: str) -> None:
    """Delete any previously generated icons for *slug* when the source icon is cleared."""
    if not slug:
        return
    for _key, filename in ALL_ICON_KEYS:
        rel_path = icon_storage_path(slug, filename)
        if default_storage.exists(rel_path):
            default_storage.delete(rel_path)


def event_media_icons(slug: str) -> dict[str, str]:
    """
    Return storage URLs for generated branding icons of *slug*, or ``{}`` if incomplete.

    Requires all generated files to be present so templates never emit broken links.
    """
    if not slug:
        return {}
    paths = [(key, icon_storage_path(slug, filename)) for key, filename in ALL_ICON_KEYS]
    if not all(default_storage.exists(rel_path) for _key, rel_path in paths):
        return {}
    return {key: default_storage.url(rel_path) for key, rel_path in paths}
