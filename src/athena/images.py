"""Validation and normalization of images that requesters attach to a task or a reply.

Every image is decoded by Pillow once, here, in the API process, and re-encoded before it is stored:

* The format comes from the file's magic bytes, never from the client's MIME type or file name. PNG, JPEG, WEBP and
  GIF (first frame) are accepted; SVG (it can carry script), HEIC/AVIF and everything else are refused.
* The byte cap is checked before Pillow sees the data, and the pixel count is read from the header before the
  pixels are decoded, so a small file that expands to gigabytes (a decompression bomb) is never decoded.
* ``verify()`` checks the file's structure, then it is reopened (Pillow requires that) and fully decoded.
* EXIF orientation is applied, the long edge is downscaled to ``max_edge`` with LANCZOS, and the image is written
  again as PNG (sources with alpha, PNG and GIF sources) or JPEG quality 90. Nothing from the original metadata is
  copied, so EXIF (GPS, camera serials), XMP, ICC and PNG text chunks are dropped.

Rejections raise ``ImageRejected`` with a stable ``code`` and a message that is safe to show and never echoes input.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import re
import unicodedata
import warnings
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

from athena.config import Settings

SUPPORTED_FORMATS = ("png", "jpeg", "webp", "gif")
STORED_MEDIA_TYPES = ("image/png", "image/jpeg")
# The formats Pillow may use when opening: anything else is refused even if its plugin is installed.
_PILLOW_FORMATS = {"png": ["PNG"], "jpeg": ["JPEG"], "webp": ["WEBP"], "gif": ["GIF"]}
JPEG_QUALITY = 90
MAX_FILENAME_STEM = 96
_FILENAME_ALLOWED = re.compile(r"[^A-Za-z0-9 ._()-]+")


class ImageRejected(ValueError):
    """The image cannot be accepted. ``message`` is user-safe and contains no input."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ImageLimits:
    max_bytes: int
    max_pixels: int
    max_edge: int

    @classmethod
    def from_settings(cls, settings: Settings) -> ImageLimits:
        return cls(max_bytes=settings.image_max_bytes, max_pixels=settings.image_max_pixels,
                   max_edge=settings.image_max_edge)


@dataclass(frozen=True)
class NormalizedImage:
    data: bytes
    media_type: str
    width: int
    height: int
    sha256: str
    source_format: str

    @property
    def byte_size(self) -> int:
        return len(self.data)


def sniff_format(raw: bytes) -> str | None:
    """The image format from the first bytes, or None when it is not one ATHENA accepts."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


def _megabytes(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} MB".replace(".0 MB", " MB")


def decode_base64(text: str, limits: ImageLimits) -> bytes:
    """Strict base64 (no whitespace, no data: prefix). The length is checked before decoding."""
    if len(text) > 4 * ((limits.max_bytes + 2) // 3):
        raise ImageRejected("image_too_large", f"each image must be at most {_megabytes(limits.max_bytes)}")
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ImageRejected("invalid_base64", "the image data is not valid base64") from exc


def _has_alpha(image: Image.Image) -> bool:
    return image.mode in ("RGBA", "LA", "PA", "RGBa", "La") or (
        image.mode == "P" and "transparency" in image.info
    )


def _flatten_mode(image: Image.Image, keep_alpha: bool) -> Image.Image:
    if image.mode in ("I;16", "I;16B", "I;16L", "I", "F"):
        # High bit depth greyscale: scale to 8 bits instead of clipping.
        image = image.convert("I").point(lambda value: value / 256).convert("L")
    return image.convert("RGBA" if keep_alpha else "RGB")


def _open(raw: bytes, fmt: str) -> Image.Image:
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        return Image.open(io.BytesIO(raw), formats=_PILLOW_FORMATS[fmt])


def normalize_image(raw: bytes, limits: ImageLimits) -> NormalizedImage:
    """Validate ``raw`` and return the image ATHENA stores and sends to models."""
    if len(raw) > limits.max_bytes:
        raise ImageRejected("image_too_large", f"each image must be at most {_megabytes(limits.max_bytes)}")
    fmt = sniff_format(raw)
    if fmt is None:
        raise ImageRejected("unsupported_image_type", "attach a PNG, JPEG, WEBP or GIF image")
    try:
        probe = _open(raw, fmt)
        width, height = probe.size
        if width <= 0 or height <= 0:
            raise ImageRejected("invalid_image", "the image has no pixels")
        if width * height > limits.max_pixels:
            raise ImageRejected("image_too_many_pixels",
                                f"the image is {width}x{height} pixels; at most {limits.max_pixels:,} pixels are "
                                "accepted")
        probe.verify()
        image = _open(raw, fmt)  # verify() leaves the image unusable; reopen to decode
        image.seek(0)  # GIF and animated WEBP: the first frame
        image.load()
        image = ImageOps.exif_transpose(image)
    except ImageRejected:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ImageRejected("image_too_many_pixels",
                            f"the image has too many pixels; at most {limits.max_pixels:,} are accepted") from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError) as exc:
        raise ImageRejected("invalid_image", "the image file is damaged or incomplete") from exc

    keep_alpha = _has_alpha(image)
    as_png = keep_alpha or fmt in ("png", "gif")
    image = _flatten_mode(image, keep_alpha)
    if max(image.size) > limits.max_edge:
        scale = limits.max_edge / max(image.size)
        size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        image = image.resize(size, Image.Resampling.LANCZOS)

    out = io.BytesIO()
    if as_png:
        image.save(out, format="PNG", optimize=True)
    else:
        image.save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    data = out.getvalue()
    return NormalizedImage(
        data=data,
        media_type="image/png" if as_png else "image/jpeg",
        width=image.width,
        height=image.height,
        sha256=hashlib.sha256(data).hexdigest(),
        source_format=fmt,
    )


def safe_filename(name: str) -> str:
    """A display name for an attachment: the last path segment, letters, digits and a few marks, at most ~100 chars.

    Control and bidirectional characters are dropped (so a name cannot fake its extension); the result is shown as
    plain text only.
    """
    base = re.split(r"[\\/]", name or "")[-1]
    base = "".join(ch for ch in unicodedata.normalize("NFKC", base) if unicodedata.category(ch)[0] != "C")
    base = _FILENAME_ALLOWED.sub("", base)
    base = re.sub(r"\s+", " ", base).strip(" .")
    if not base:
        return "image"
    stem, dot, ext = base.rpartition(".")
    if not dot or not stem or len(ext) > 10:
        return base[:MAX_FILENAME_STEM]
    return f"{stem[:MAX_FILENAME_STEM]}.{ext}"
