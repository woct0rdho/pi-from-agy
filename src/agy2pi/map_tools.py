"""Tool-call and model-id mapping between Antigravity and Pi vocabulary."""

import os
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

# `run_command` is renamed to the shell tool Pi exposes on this platform.
SHELL_TOOLS = ("bash", "powershell")
DEFAULT_SHELL_TOOL = "powershell" if os.name == "nt" else "bash"

RENAMED_TOOLS = {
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


def _seconds(timeout_ms: int) -> int | float:
    """Antigravity records TimeoutMs. Pi's bash/powershell tools take seconds."""
    return timeout_ms // 1000 if timeout_ms % 1000 == 0 else timeout_ms / 1000


def _mapped_edits(args: dict[str, Any]) -> list[dict[str, str]]:
    edits: list[dict[str, str]] = []
    raw_edits = args.get("Edits")
    if isinstance(raw_edits, list):
        for item in raw_edits:
            if not isinstance(item, dict):
                continue
            target = item.get("Target")
            replacement = item.get("Replacement")
            if isinstance(target, str) and isinstance(replacement, str):
                edits.append({"oldText": target, "newText": replacement})
    if not edits:
        target = args.get("Target")
        replacement = args.get("Replacement")
        if isinstance(target, str) and isinstance(replacement, str):
            edits.append({"oldText": target, "newText": replacement})
    return edits


def map_call(call: Call, rename: bool, shell_tool: str | None = None) -> MappedCall:
    """Translate one recorded Antigravity call into Pi vocabulary (lossless).

    `shell_tool` selects the Pi shell builtin used for `run_command`: `bash` on
    POSIX, `powershell` on Windows. Unknown/extra arguments are kept under `_agy`.
    """
    shell_tool = shell_tool or DEFAULT_SHELL_TOOL
    if shell_tool not in SHELL_TOOLS:
        raise ValueError(f"shell_tool must be one of {SHELL_TOOLS}, got {shell_tool!r}")

    if not rename:
        return MappedCall(name=call.name, arguments=dict(call.arguments))

    args = call.arguments or {}
    notes: list[str] = []
    extras = dict(args)

    if call.name == "run_command":
        command = args.get("CommandLine") or args.get("command")
        if isinstance(command, str) and command:
            mapped: dict[str, Any] = {"command": command}
            extras.pop("CommandLine", None)
            extras.pop("command", None)
            timeout_ms = _as_int(args.get("TimeoutMs"))
            if timeout_ms is not None and timeout_ms > 0:
                mapped["timeout"] = _seconds(timeout_ms)
                extras.pop("TimeoutMs", None)
            elif "timeout" in args:
                # Already in Pi's unit (seconds) - keep it, do not reinterpret.
                mapped["timeout"] = args["timeout"]
                extras.pop("timeout", None)
            if extras:
                mapped["_agy"] = extras
            return MappedCall(name=shell_tool, arguments=mapped, notes=notes)
        notes.append(f"{call.name} args did not carry CommandLine. Kept verbatim")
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
            for key in ("Path", "path", "StartLine", "EndLine"):
                extras.pop(key, None)
            if extras:
                mapped["_agy"] = extras
            return MappedCall(name="read", arguments=mapped, notes=notes)
        notes.append("read_file args did not carry Path. Kept verbatim")
        return MappedCall(name=call.name, arguments=dict(args), notes=notes)

    if call.name == "write_file":
        path = args.get("Path") or args.get("path")
        content = args.get("Content")
        if isinstance(path, str) and path and isinstance(content, str):
            for key in ("Path", "path", "Content"):
                extras.pop(key, None)
            mapped = {"path": path, "content": content}
            if extras:
                mapped["_agy"] = extras
            return MappedCall(name="write", arguments=mapped, notes=notes)
        notes.append("write_file args incomplete. Kept verbatim")
        return MappedCall(name=call.name, arguments=dict(args), notes=notes)

    if call.name == "edit_file":
        path = args.get("Path") or args.get("path")
        mapped_edits = _mapped_edits(args)
        if isinstance(path, str) and path and mapped_edits:
            for key in ("Path", "path", "Target", "Replacement", "Edits"):
                extras.pop(key, None)
            mapped = {"path": path, "edits": mapped_edits}
            if extras:
                mapped["_agy"] = extras
            return MappedCall(name="edit", arguments=mapped, notes=notes)
        notes.append("edit_file args did not carry (Path, Target/Replacement or Edits). Kept verbatim")
        return MappedCall(name=call.name, arguments=dict(args), notes=notes)

    return MappedCall(name=call.name, arguments=dict(args))
