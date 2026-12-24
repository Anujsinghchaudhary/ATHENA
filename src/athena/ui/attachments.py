"""What the composer and the reply bar send when the user attaches images. Pure helpers, no Streamlit import.

The checks here only give quick feedback in the browser session; the API validates and normalizes every image again
(athena.images) and is the only check that counts.
"""

from __future__ import annotations

import base64
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from athena.images import safe_filename

FILE_TYPES = ["png", "jpg", "jpeg", "webp", "gif"]
DEFAULT_TEXT = "Please analyse the attached image(s)."
PROVIDER_NOTICE = "Images you attach are sent to the model's provider with your message."
NO_VISION_NOTICE = "This model cannot view images. Pick a model with image support to attach screenshots."
# The client's guess from the file name; the API decides the real type from the bytes.
_MEDIA_TYPES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp",
                "gif": "image/gif"}


@dataclass(frozen=True)
class Upload:
    name: str
    data: bytes


@dataclass(frozen=True)
class Submission:
    text: str
    images: list[dict[str, str]] = field(default_factory=list)
    error: str | None = None

    @property
    def ready(self) -> bool:
        """Something to send and nothing wrong with it."""
        return self.error is None and bool(self.text)


def upload_size_mb(max_bytes: int) -> int:
    """``st.chat_input(max_upload_size=...)`` takes whole megabytes."""
    return max(1, math.ceil(max_bytes / (1024 * 1024)))


def read_chat_value(value: Any) -> tuple[str, list[Upload]]:
    """(text, files) from what ``st.chat_input`` returned: None, a string, or a value with ``text`` and ``files``."""
    if value is None:
        return "", []
    if isinstance(value, str):
        return value, []
    files = [Upload(name=str(getattr(f, "name", "") or ""), data=f.getvalue()) for f in getattr(value, "files", None)
             or []]
    return str(getattr(value, "text", "") or ""), files


def _megabytes(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} MB".replace(".0 MB", " MB")


def build_submission(text: str, files: Sequence[Upload], *, vision: bool, max_images: int,
                     max_bytes: int) -> Submission:
    """Text only, images only (with ``DEFAULT_TEXT``), or both. ``error`` explains why nothing can be sent."""
    text = (text or "").strip()
    if not files:
        return Submission(text=text)
    if not vision:
        return Submission(text=text, error=NO_VISION_NOTICE)
    if len(files) > max_images:
        return Submission(text=text, error=f"Attach at most {max_images} images to one message.")
    images = []
    for upload in files:
        name = safe_filename(upload.name)
        if not upload.data:
            return Submission(text=text, error=f"{name} is empty.")
        if len(upload.data) > max_bytes:
            return Submission(text=text, error=f"{name} is larger than {_megabytes(max_bytes)}.")
        extension = name.rpartition(".")[2].lower()
        images.append({"media_type": _MEDIA_TYPES.get(extension, "application/octet-stream"),
                       "data_b64": base64.b64encode(upload.data).decode("ascii"), "filename": name})
    return Submission(text=text or DEFAULT_TEXT, images=images)
