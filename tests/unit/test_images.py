"""Image validation and normalization (athena.images): what is accepted, what is stripped, what is refused."""

from __future__ import annotations

import base64
import hashlib
import io
import struct
import zlib

import pytest
from PIL import Image

from athena.config import Settings
from athena.images import (
    ImageLimits,
    ImageRejected,
    decode_base64,
    normalize_image,
    safe_filename,
    sniff_format,
)
from tests.support.make_fixture_images import FIXTURE

LIMITS = ImageLimits(max_bytes=5 * 1024 * 1024, max_pixels=40_000_000, max_edge=1568)


def encode(image: Image.Image, fmt: str, **params) -> bytes:
    out = io.BytesIO()
    image.save(out, format=fmt, **params)
    return out.getvalue()


def reopen(data: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


def rgb(size=(64, 32), color=(10, 120, 200)) -> Image.Image:
    return Image.new("RGB", size, color)


# Accepted formats ----------------------------------------------------------------------------------------
@pytest.mark.parametrize(("fmt", "expected"), [
    ("PNG", "image/png"),
    ("JPEG", "image/jpeg"),
    ("WEBP", "image/jpeg"),  # no alpha: re-encoded as JPEG
    ("GIF", "image/png"),
])
def test_supported_formats_are_normalized_to_png_or_jpeg(fmt, expected):
    result = normalize_image(encode(rgb(), fmt), LIMITS)
    assert result.media_type == expected
    assert (result.width, result.height) == (64, 32)
    decoded = reopen(result.data)
    assert decoded.size == (64, 32)
    assert decoded.format == expected.split("/")[1].upper()
    assert result.sha256 == hashlib.sha256(result.data).hexdigest()
    assert result.byte_size == len(result.data)


def test_alpha_is_kept_as_png():
    transparent = Image.new("RGBA", (20, 20), (255, 0, 0, 0))
    for fmt in ("PNG", "WEBP"):
        result = normalize_image(encode(transparent, fmt), LIMITS)
        assert result.media_type == "image/png"
        assert reopen(result.data).mode == "RGBA"


def test_animated_gif_keeps_the_first_frame():
    frames = [rgb((16, 16), (255, 0, 0)), rgb((16, 16), (0, 255, 0))]
    raw = encode(frames[0], "GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    result = normalize_image(raw, LIMITS)
    decoded = reopen(result.data).convert("RGB")
    assert getattr(reopen(result.data), "n_frames", 1) == 1
    red, green, _ = decoded.getpixel((8, 8))
    assert red > 200 and green < 50


def test_the_committed_fixture_is_a_png_screenshot():
    result = normalize_image(FIXTURE.read_bytes(), LIMITS)
    assert (result.media_type, result.width, result.height) == ("image/png", 480, 160)


def test_format_is_sniffed_from_magic_bytes():
    assert sniff_format(encode(rgb(), "PNG")) == "png"
    assert sniff_format(encode(rgb(), "JPEG")) == "jpeg"
    assert sniff_format(encode(rgb(), "WEBP")) == "webp"
    assert sniff_format(encode(rgb(), "GIF")) == "gif"
    assert sniff_format(b"<svg xmlns='http://www.w3.org/2000/svg'/>") is None
    assert sniff_format(b"") is None


# Metadata and geometry -----------------------------------------------------------------------------------
def _exif_with_gps_and_rotation() -> Image.Exif:
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: rotate 90 degrees clockwise to display
    exif[0x010F] = "PhoneMaker"
    gps = exif.get_ifd(0x8825)
    gps[1] = "N"
    gps[2] = (52.0, 31.0, 12.0)
    return exif


def test_exif_and_gps_are_removed_and_rotation_is_applied():
    raw = encode(rgb((80, 40)), "JPEG", exif=_exif_with_gps_and_rotation())
    assert b"PhoneMaker" in raw
    result = normalize_image(raw, LIMITS)
    assert b"PhoneMaker" not in result.data
    decoded = reopen(result.data)
    assert dict(decoded.getexif()) == {}
    assert "exif" not in decoded.info
    assert (result.width, result.height) == (40, 80)  # transposed
    assert decoded.size == (40, 80)


def test_png_text_chunks_are_removed():
    from PIL import PngImagePlugin

    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", "secret location")
    result = normalize_image(encode(rgb(), "PNG", pnginfo=info), LIMITS)
    assert b"secret location" not in result.data
    assert "Comment" not in reopen(result.data).info


def test_large_images_are_downscaled_keeping_the_aspect_ratio():
    result = normalize_image(encode(rgb((3000, 1500)), "PNG"), LIMITS)
    assert (result.width, result.height) == (1568, 784)
    tall = normalize_image(encode(rgb((500, 2000)), "JPEG"), LIMITS)
    assert (tall.width, tall.height) == (392, 1568)


def test_small_images_are_not_upscaled():
    result = normalize_image(encode(rgb((10, 5)), "PNG"), LIMITS)
    assert (result.width, result.height) == (10, 5)


def test_cmyk_and_palette_images_are_converted():
    cmyk = Image.new("CMYK", (12, 12), (0, 255, 255, 0))
    assert reopen(normalize_image(encode(cmyk, "JPEG"), LIMITS).data).mode == "RGB"
    palette = rgb((12, 12)).convert("P")
    assert normalize_image(encode(palette, "PNG"), LIMITS).media_type == "image/png"


# Refused input -------------------------------------------------------------------------------------------
def _code(raw: bytes, limits: ImageLimits = LIMITS) -> str:
    with pytest.raises(ImageRejected) as info:
        normalize_image(raw, limits)
    assert info.value.message  # user-safe text
    return info.value.code


def test_oversized_input_is_refused_before_decoding():
    small = ImageLimits(max_bytes=1000, max_pixels=40_000_000, max_edge=1568)
    assert _code(b"\x89PNG\r\n\x1a\n" + b"\0" * 2000, small) == "image_too_large"


def _png_with_declared_size(width: int, height: int) -> bytes:
    raw = bytearray(encode(Image.new("1", (8, 8)), "PNG"))
    ihdr = raw.index(b"IHDR")
    raw[ihdr + 4:ihdr + 12] = struct.pack(">II", width, height)
    crc = zlib.crc32(bytes(raw[ihdr:ihdr + 17])) & 0xFFFFFFFF
    raw[ihdr + 17:ihdr + 21] = struct.pack(">I", crc)
    return bytes(raw)


def test_decompression_bombs_are_refused_from_the_header():
    assert _code(_png_with_declared_size(50_000, 50_000)) == "image_too_many_pixels"
    assert _code(_png_with_declared_size(8_000, 6_000)) == "image_too_many_pixels"  # below Pillow's own limit


@pytest.mark.parametrize("raw", [
    b"<?xml version='1.0'?><svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
    b"<svg xmlns='http://www.w3.org/2000/svg'/>",
    b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic",
    b"\x00\x00\x00\x18ftypavif\x00\x00\x00\x00avifmif1",
    b"hello, this is a text file renamed to picture.png",
    b"%PDF-1.7\n",
    b"",
])
def test_other_content_is_refused_as_unsupported(raw):
    assert _code(raw) == "unsupported_image_type"


def test_truncated_images_are_refused():
    raw = encode(rgb((200, 200), (1, 2, 3)), "PNG")
    assert _code(raw[: len(raw) // 2]) == "invalid_image"
    jpeg = encode(Image.effect_noise((200, 200), 64).convert("RGB"), "JPEG")
    assert _code(jpeg[:200]) == "invalid_image"


def test_rejection_messages_never_echo_the_input():
    raw = b"<svg>" + b"A" * 500
    with pytest.raises(ImageRejected) as info:
        normalize_image(raw, LIMITS)
    assert "AAAA" not in str(info.value) and "AAAA" not in info.value.message


# Base64 and filenames ------------------------------------------------------------------------------------
def test_base64_is_strict():
    data = encode(rgb(), "PNG")
    assert decode_base64(base64.b64encode(data).decode(), LIMITS) == data
    for bad in ("not base64!!", "QUJD\nRA==", "data:image/png;base64,AAAA"):
        with pytest.raises(ImageRejected) as info:
            decode_base64(bad, LIMITS)
        assert info.value.code == "invalid_base64"


def test_base64_longer_than_the_byte_cap_is_refused_without_decoding():
    small = ImageLimits(max_bytes=30, max_pixels=1000, max_edge=10)
    with pytest.raises(ImageRejected) as info:
        decode_base64("A" * 200, small)
    assert info.value.code == "image_too_large"


@pytest.mark.parametrize(("name", "expected"), [
    ("screenshot.png", "screenshot.png"),
    ("../../etc/passwd", "passwd"),
    ("C:\\Users\\me\\Desktop\\shot 1.jpg", "shot 1.jpg"),
    ("<b>x</b>\n.png", "b.png"),
    ("evil\u202egnp.exe", "evilgnp.exe"),
    ("...", "image"),
    ("", "image"),
    ("a" * 300 + ".png", "a" * 96 + ".png"),
])
def test_filenames_are_sanitized(name, expected):
    assert safe_filename(name) == expected


def test_limits_come_from_settings():
    settings = Settings(image_max_bytes=12_345, image_max_pixels=56_789, image_max_edge=900)
    assert ImageLimits.from_settings(settings) == ImageLimits(max_bytes=12_345, max_pixels=56_789, max_edge=900)


def test_settings_defaults_and_bounds():
    settings = Settings()
    assert (settings.image_max_bytes, settings.image_max_per_message, settings.image_max_pixels,
            settings.image_max_edge, settings.image_max_in_context) == (5_242_880, 4, 40_000_000, 1568, 8)
    with pytest.raises(ValueError):
        Settings(image_max_per_message=0)
    with pytest.raises(ValueError):
        Settings(image_max_edge=10)
