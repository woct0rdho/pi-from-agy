"""Tool-call and model-id mapping between Antigravity and Pi vocabulary."""

from dataclasses import dataclass, field
from typing import Any

from .model import Call

# Pi's own thinking-level suffixes (see pi-antigravity src/models/grouping.ts).
THINKING_SUFFIXES: tuple[tuple[str, str], ...] = (
    ("extra-low", "low"),
    ("extra-high", "xhigh"),
    ("xhigh", "xhigh"),
    ("thinking", "high"),
    ("minimal", "minimal"),
    ("medium", "medium"),
    ("high", "high"),
    ("low", "low"),
)
EXTRA_SUFFIXES: tuple[str, ...] = ("tiered",)

RENAMED_TOOLS = {
    "run_command": "powershell",
    "read_file": "read",
    "write_file": "write",
    "edit_file": "edit",
}


@dataclass
class MappedCall:
    name: str
    arguments: dict[str, Any]
    notes: list[str] = field(default_factory=list)


def split_model(runtime_id: str | None) -> tuple[str | None, str | None]:
    """`gemini-4-hydrogen-tiered-high` -> ("gemini-4-hydrogen", "high")."""
    if not runtime_id:
        return None, None
    base = runtime_id
    level: str | None = None
    changed = True
    while changed:
        changed = False
        for suffix, mapped in THINKING_SUFFIXES:
            if base.endswith("-" + suffix) and len(base) > len(suffix) + 1:
                base = base[: -(len(suffix) + 1)]
                level = level or mapped
                changed = True
                break
        if changed:
            continue
        for suffix in EXTRA_SUFFIXES:
            if base.endswith("-" + suffix) and len(base) > len(suffix) + 1:
                base = base[: -(len(suffix) + 1)]
                changed = True
    return base or runtime_id, level


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def map_call(call: Call, rename: bool) -> MappedCall:
    """Translate one recorded Antigravity call into Pi vocabulary (lossless)."""
    if not rename or call.name not in RENAMED_TOOLS:
        return MappedCall(name=call.name, arguments=dict(call.arguments))

    args = call.arguments or {}
    notes: list[str] = []
    extras = dict(args)

    if call.name == "run_command":
        command = args.get("CommandLine") or args.get("command")
        if isinstance(command, str) and command:
            mapped: dict[str, Any] = {"command": command}
            extras.pop("CommandLine", None)
            timeout = _as_int(args.get("TimeoutMs") or args.get("timeout"))
            if timeout is not None:
                mapped["timeout"] = timeout
                extras.pop("TimeoutMs", None)
                extras.pop("timeout", None)
            leftovers = {k: v for k, v in extras.items() if k not in ("CommandLine",)}
            if leftovers:
                mapped["_agy"] = leftovers
            return MappedCall(name="powershell", arguments=mapped, notes=notes)
        notes.append("run_command args did not carry CommandLine. Kept verbatim")
        return MappedCall(name=call.name, arguments=dict(args), notes=notes)

    if call.name == "read_file":
        path = args.get("Path") or args.get("path")
        if isinstance(path, str) and path:
            mapped = {"path": path}
            start = _as_int(args.get("StartLine"))
            end = _as_int(args.get("EndLine"))
            if start is not None and start > 0:
                mapped["offset"] = start
            if start is not None and end is not None and end >= start:
                mapped["limit"] = end - start + 1
            extras.pop("Path", None)
            extras.pop("StartLine", None)
            extras.pop("EndLine", None)
            if extras:
                mapped["_agy"] = extras
            return MappedCall(name="read", arguments=mapped, notes=notes)
        notes.append("read_file args did not carry Path. Kept verbatim")
        return MappedCall(name=call.name, arguments=dict(args), notes=notes)

    if call.name == "write_file":
        path = args.get("Path") or args.get("path")
        content = args.get("Content")
        if isinstance(path, str) and path and isinstance(content, str):
            extras.pop("Path", None)
            extras.pop("Content", None)
            mapped = {"path": path, "content": content}
            if extras:
                mapped["_agy"] = extras
            return MappedCall(name="write", arguments=mapped, notes=notes)
        notes.append("write_file args incomplete. Kept verbatim")
        return MappedCall(name=call.name, arguments=dict(args), notes=notes)

    if call.name == "edit_file":
        path = args.get("Path") or args.get("path")
        target = args.get("Target")
        replacement = args.get("Replacement")
        if isinstance(path, str) and path and isinstance(target, str) and isinstance(replacement, str):
            extras.pop("Path", None)
            extras.pop("Target", None)
            extras.pop("Replacement", None)
            mapped = {"path": path, "edits": [{"oldText": target, "newText": replacement}]}
            if extras:
                mapped["_agy"] = extras
            return MappedCall(name="edit", arguments=mapped, notes=notes)
        notes.append("edit_file args did not carry Target/Replacement. Kept verbatim")
        return MappedCall(name=call.name, arguments=dict(args), notes=notes)

    return MappedCall(name=call.name, arguments=dict(args))
