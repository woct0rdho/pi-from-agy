"""Image handling for converted sessions.

Antigravity keeps step media as files under `brain/<conversation>/.system_generated/logs/media/`.
Pi carries images as `image` content blocks, so an import embeds them the same way Pi
stores a pasted image. `inline` is the only faithful policy. `skip` drops media and counts
it. `max_image_bytes` bounds a single file (base64 inflates by ~4/3, and Pi's own
`processImage` has a comparable cap).
"""

import base64
from dataclasses import dataclass, field
from pathlib import Path

IMAGE_MODES = ("inline", "skip")


@dataclass
class ImageDecision:
    inline_blocks: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)


def resolve_image(path: str, mime_type: str, mode: str, max_bytes: int) -> ImageDecision:
    decision = ImageDecision()
    file = Path(path)
    if mode == "skip":
        decision.skipped.append({"path": path, "mimeType": mime_type, "reason": "mode-skip"})
        return decision
    try:
        size = file.stat().st_size
    except OSError:
        decision.skipped.append({"path": path, "mimeType": mime_type, "reason": "unreadable"})
        return decision
    if size > max_bytes:
        decision.skipped.append(
            {"path": path, "mimeType": mime_type, "bytes": size, "reason": "over-cap"}
        )
        return decision
    try:
        data = base64.b64encode(file.read_bytes()).decode("ascii")
    except OSError:
        decision.skipped.append({"path": path, "mimeType": mime_type, "reason": "unreadable"})
        return decision
    decision.inline_blocks.append({"type": "image", "data": data, "mimeType": mime_type})
    return decision
