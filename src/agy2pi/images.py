"""Image handling for converted sessions.

Antigravity keeps step media as files under `brain/<conversation>/.system_generated/logs/media/`.
Two policies:
- `reference` (default) - do not inline bytes. Record an invisible provenance entry with
  the absolute path, which Pi's own `read` tool can open. Keeps sessions small and loses
  nothing: the bytes stay in the Antigravity store.
- `inline` - embed base64 blocks (bounded by `max_image_bytes`), so the images are part
  of the conversation the model sees, exactly as Pi stores pasted images.
- `skip` - count only.
"""

from dataclasses import dataclass, field
from pathlib import Path

IMAGE_MODES = ("reference", "inline", "skip")


@dataclass
class ImageDecision:
    inline_blocks: list[dict] = field(default_factory=list)
    references: list[dict] = field(default_factory=list)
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
    if mode == "reference":
        decision.references.append({"path": path, "mimeType": mime_type, "bytes": size})
        return decision
    if size > max_bytes:
        decision.skipped.append(
            {"path": path, "mimeType": mime_type, "bytes": size, "reason": "over-cap"}
        )
        return decision
    import base64

    try:
        data = base64.b64encode(file.read_bytes()).decode("ascii")
    except OSError:
        decision.skipped.append({"path": path, "mimeType": mime_type, "reason": "unreadable"})
        return decision
    decision.inline_blocks.append({"type": "image", "data": data, "mimeType": mime_type})
    return decision


def reference_entry(step_index: int, timestamp: str, references: list[dict]) -> dict:
    """Invisible provenance entry naming the media files a step carried."""
    return {
        "type": "custom",
        "customType": "agy.image",
        "data": {"step": step_index, "images": references},
        "timestamp": timestamp,
    }
