"""Writes tests/fixtures/images/error_dialog.png, a small screenshot-like image with readable text.

Run once (the output is committed): .venv\\Scripts\\python.exe -m tests.support.make_fixture_images
"""

from __future__ import annotations

from PIL import Image, ImageDraw, ImageFont

from tests.support.paths import REPO_ROOT

FIXTURE = REPO_ROOT / "tests" / "fixtures" / "images" / "error_dialog.png"
TEXT = "ERROR 503 upstream timeout"


def draw_error_dialog() -> Image.Image:
    image = Image.new("RGB", (480, 160), (245, 245, 245))
    draw = ImageDraw.Draw(image)
    draw.rectangle((10, 10, 470, 150), outline=(200, 30, 30), width=3)
    draw.rectangle((10, 10, 470, 44), fill=(200, 30, 30))
    font = ImageFont.load_default(size=22)
    draw.text((24, 14), "Checkout service", fill=(255, 255, 255), font=font)
    draw.text((24, 80), TEXT, fill=(20, 20, 20), font=font)
    return image


def main() -> None:
    FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    draw_error_dialog().save(FIXTURE, format="PNG", optimize=True)
    print(FIXTURE)


if __name__ == "__main__":
    main()
