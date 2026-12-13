"""Files a model has to look at instead of read: photos, screenshots, scans (ADR 0047).

``kind`` tells from type and name whether a file is an image or a PDF. ``prepare`` turns it
into an attachment for the AI gateway: an image is turned upright (EXIF), scaled down so its
long edge is at most ``JEEVES_VISION_MAX_EDGE`` pixels and sent as JPEG (a phone photo of a few
megabytes becomes a few hundred kilobytes; the model would scale it down anyway, we only stop
paying for the transfer). A PDF goes as it is, up to ``JEEVES_VISION_MAX_PDF_PAGES`` pages.
Nothing here calls a model.
"""

from __future__ import annotations

import io

from django.conf import settings
from PIL import Image, ImageOps, UnidentifiedImageError
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from jeeves.ai.gateway import Attachment

IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff")
JPEG_QUALITY = 85
# Decompression bombs: refuse anything above this many pixels before decoding.
MAX_PIXELS = 60_000_000


class VisualError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def kind(content_type: str, filename: str = "") -> str:
    """``"image"``, ``"pdf"`` or ``""``."""
    content_type = (content_type or "").split(";")[0].strip().lower()
    name = (filename or "").lower()
    if content_type == "application/pdf" or name.endswith(".pdf"):
        return "pdf"
    if content_type.startswith("image/") or name.endswith(IMAGE_SUFFIXES):
        return "image"
    return ""


def prepare(data: bytes, content_type: str, filename: str = "") -> Attachment:
    """An attachment the gateway accepts, or ``VisualError`` with a loggable reason."""
    what = kind(content_type, filename)
    if what == "pdf":
        return _pdf(data)
    if what == "image":
        return _image(data)
    raise VisualError("Not an image or PDF.", reason="not_visual")


def _pdf(data: bytes) -> Attachment:
    try:
        pages = len(PdfReader(io.BytesIO(data)).pages)
    except (PdfReadError, ValueError, KeyError, TypeError) as exc:
        raise VisualError("PDF could not be read.", reason="pdf_unreadable") from exc
    if pages == 0:
        raise VisualError("PDF has no pages.", reason="pdf_empty")
    if pages > settings.JEEVES_VISION_MAX_PDF_PAGES:
        raise VisualError("PDF has too many pages for vision.", reason="too_many_pages")
    return Attachment("application/pdf", data)


def _image(data: bytes) -> Attachment:
    try:
        with Image.open(io.BytesIO(data)) as probe:
            width, height = probe.size
            if width * height > MAX_PIXELS:
                raise VisualError("Image is too large.", reason="image_too_large")
            probe.seek(0)  # first frame of an animated GIF or multi-page TIFF
            image = ImageOps.exif_transpose(probe)
            image.thumbnail((settings.JEEVES_VISION_MAX_EDGE,) * 2)
            if image.mode not in ("RGB", "L"):
                image = _flatten(image)
            out = io.BytesIO()
            image.save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        # HEIC and other formats Pillow cannot decode land here.
        raise VisualError("Image could not be read.", reason="image_unreadable") from exc
    return Attachment("image/jpeg", out.getvalue())


def _flatten(image: Image.Image) -> Image.Image:
    """Transparent areas become white instead of black (screenshots, PNG receipts)."""
    rgba = image.convert("RGBA")
    background = Image.new("RGB", rgba.size, (255, 255, 255))
    background.paste(rgba, mask=rgba.getchannel("A"))
    return background
