"""Which attached images an LLM call sends, and the text that stands in for the others.

Graph state keeps image references (``Message.images``) only. For each call, ``prepare_images`` picks the newest
``ATHENA_IMAGE_MAX_IN_CONTEXT`` images of the conversation, loads their bytes through the worker's loader and
returns them beside a copy of the messages. Every image that is not sent leaves a short note in its message, so
the model knows an image was there: older than the budget, deleted, or the current model cannot view images.
"""

from __future__ import annotations

import base64
from collections.abc import Callable

from athena.models import IMAGE_UNAVAILABLE, ImageData, ImageRef, Message

# (run id, attachment ids) -> {id: (media type, bytes)} for the ids that still exist in that run.
ImageLoader = Callable[[str, list[str]], dict[str, tuple[str, bytes]]]

NO_VISION = "[image attached; current model cannot view images]"
OMITTED = "[earlier image {name} omitted to stay within the image budget]"
UNAVAILABLE = IMAGE_UNAVAILABLE


def _note(content: str, notes: list[str]) -> str:
    if not notes:
        return content
    return f"{content}\n\n" + "\n".join(notes) if content else "\n".join(notes)


def prepare_images(
    messages: list[Message], *, run_id: str, vision: bool, max_images: int, load: ImageLoader | None,
) -> tuple[list[Message], dict[str, ImageData]]:
    """(messages to send, image data by id). ``messages`` are not modified."""
    ordered = [ref.id for message in messages if message.role == "user" for ref in message.images or []]
    if not ordered:
        return messages, {}
    keep = set(ordered[-max_images:]) if vision and max_images > 0 else set()
    wanted = [image_id for image_id in dict.fromkeys(ordered) if image_id in keep]
    loaded = load(run_id, wanted) if wanted and load is not None else {}

    prepared: list[Message] = []
    for message in messages:
        if not message.images:
            prepared.append(message)
            continue
        sent: list[ImageRef] = []
        notes: list[str] = []
        for ref in message.images:
            if message.role != "user" or not vision:
                notes.append(NO_VISION)
            elif ref.id not in keep:
                notes.append(OMITTED.format(name=ref.filename or "image"))
            elif ref.id not in loaded:
                notes.append(UNAVAILABLE)
            else:
                sent.append(ref)
        prepared.append(message.model_copy(update={"images": sent or None, "content": _note(message.content, notes)}))
    data = {image_id: ImageData(media_type=media_type, data_b64=base64.b64encode(raw).decode("ascii"))
            for image_id, (media_type, raw) in loaded.items() if image_id in keep}
    return prepared, data


def latest_images(raw_messages: list[dict]) -> list[dict] | None:
    """The image references of the newest user message that has any (a specialist's delegation carries them)."""
    for message in reversed(raw_messages):
        if message.get("role") == "user" and message.get("images"):
            return list(message["images"])
    return None
