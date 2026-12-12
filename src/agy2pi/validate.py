"""Content-level validation: every source string/blob must appear in the Pi session.

Counts alone can hide a swapped field (two texts of equal length). This module walks the
source conversation and looks each piece up in the converted session: user text, assistant
text, thinking text, tool-call name+arguments, tool-result text, compaction summary, and
tool-call signature bytes.
"""

import base64
import json
from dataclasses import dataclass, field
from pathlib import Path

from .map_tools import map_call
from .model import Conversation


@dataclass
class ContentCheck:
    ok: bool
    checked: dict = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"ok": self.ok, "checked": self.checked, "missing": self.missing[:20], "missingTotal": len(self.missing)}


def _normalize(text: str | None) -> str:
    return (text or "").replace("\r\n", "\n").strip()


def _collect(session_path: Path) -> dict:
    users: set[str] = set()
    assistants: set[str] = set()
    thinking: set[str] = set()
    results: set[str] = set()
    summaries: set[str] = set()
    calls: set[tuple[str, str]] = set()
    signatures: set[bytes] = set()

    for raw in session_path.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        entry = json.loads(raw)
        if entry.get("type") == "compaction":
            summaries.add(_normalize(entry.get("summary")))
            continue
        if entry.get("type") == "custom_message":
            results.add(_normalize(entry.get("content")))  # system messages share the text space
            continue
        if entry.get("type") != "message":
            continue
        message = entry["message"]
        role = message.get("role")
        content = message.get("content")
        if role == "user":
            if isinstance(content, str):
                users.add(_normalize(content))
            elif isinstance(content, list):
                users.add(_normalize("".join(block.get("text", "") for block in content if block.get("type") == "text")))
        elif role == "assistant":
            for block in content:
                if block.get("type") == "text":
                    assistants.add(_normalize(block.get("text")))
                elif block.get("type") == "thinking":
                    thinking.add(_normalize(block.get("thinking")))
                elif block.get("type") == "toolCall":
                    calls.add(
                        (
                            block.get("name"),
                            json.dumps(block.get("arguments"), sort_keys=True, ensure_ascii=False),
                        )
                    )
                    signature = block.get("thoughtSignature")
                    if signature:
                        signatures.add(base64.b64decode(signature))
        elif role == "toolResult":
            texts = "".join(
                block.get("text", "") for block in content if block.get("type") == "text"
            )
            results.add(_normalize(texts))
    return {
        "users": users,
        "assistants": assistants,
        "thinking": thinking,
        "results": results,
        "summaries": summaries,
        "calls": calls,
        "signatures": signatures,
    }


def check_content(
    conversation: Conversation, session_path: Path, *, rename_tools: bool = True
) -> ContentCheck:
    pool = _collect(session_path)
    counters = {
        "users": 0,
        "assistants": 0,
        "thinking": 0,
        "calls": 0,
        "results": 0,
        "summaries": 0,
        "signatures": 0,
    }
    missing: list[str] = []

    def lookup(bucket: str, value, label: str) -> None:
        counters[bucket] += 1
        if value not in pool[bucket]:
            missing.append(label)

    for step in conversation.steps:
        if step.kind == "user" and _normalize(step.text):
            lookup("users", _normalize(step.text), f"user step {step.idx}")
        elif step.kind == "planner":
            if _normalize(step.text):
                lookup("assistants", _normalize(step.text), f"assistant text step {step.idx}")
            if _normalize(step.thinking):
                lookup("thinking", _normalize(step.thinking), f"thinking step {step.idx}")
            for call in step.calls:
                mapped = map_call(call, rename_tools)
                lookup(
                    "calls",
                    (mapped.name, json.dumps(mapped.arguments, sort_keys=True, ensure_ascii=False)),
                    f"call {call.id} ({call.name}) at step {step.idx}",
                )
                if call.signature:
                    lookup("signatures", call.signature, f"signature of call {call.id}")
        elif step.kind == "tool_result" and _normalize(step.text):
            lookup("results", _normalize(step.text), f"tool result step {step.idx}")
        elif step.kind == "system" and _normalize(step.text):
            lookup("results", _normalize(step.text), f"system message step {step.idx}")
        elif step.kind == "checkpoint" and step.summary:
            lookup("summaries", _normalize(step.summary), f"summary at checkpoint {step.idx}")

    return ContentCheck(ok=not missing, checked=counters, missing=missing)


def check_subagent_children(written: list[Path]) -> list[str]:
    problems: list[str] = []
    for path in written:
        try:
            header = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
        except (OSError, json.JSONDecodeError, IndexError) as exc:
            problems.append(f"{path.name}: unreadable header ({exc})")
            continue
        parent = header.get("parentSession")
        if not parent:
            problems.append(f"{path.name}: no parentSession")
            continue
        if not Path(parent).exists():
            problems.append(f"{path.name}: parentSession does not exist ({parent})")
    return problems
