"""Content-level validation: every source string/blob must appear in the Pi session.

Counts alone can hide a swapped field (two texts of equal length). This module walks the
source conversation and looks each piece up in the converted session: user text, assistant
text, thinking text, tool-call name+arguments, tool-result text, compaction summary, and
tool-call signature bytes.
"""

import base64
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .edit_diff import edits_have_change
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
    results_by_id: dict[str, str] = {}
    summaries: set[str] = set()
    calls: set[tuple[str, str]] = set()
    calls_by_id: dict[str, dict] = {}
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
                    raw_signature = base64.b64decode(signature) if signature else None
                    calls_by_id[block.get("id")] = {
                        "name": block.get("name"),
                        "arguments": block.get("arguments"),
                        "signature": raw_signature,
                    }
                    if signature:
                        signatures.add(raw_signature)
        elif role == "toolResult":
            texts = "".join(
                block.get("text", "") for block in content if block.get("type") == "text"
            )
            results.add(_normalize(texts))
            results_by_id[message.get("toolCallId")] = _normalize(texts)
    return {
        "users": users,
        "assistants": assistants,
        "thinking": thinking,
        "results": results,
        "resultsById": results_by_id,
        "summaries": summaries,
        "calls": calls,
        "callsById": calls_by_id,
        "signatures": signatures,
    }


def check_content(
    conversation: Conversation,
    session_path: Path,
    *,
    rename_tools: bool = True,
    shell_tool: str | None = None,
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
                mapped = map_call(call, rename_tools, shell_tool)
                label = f"call {call.id} ({call.name}) at step {step.idx}"
                lookup(
                    "calls",
                    (mapped.name, json.dumps(mapped.arguments, sort_keys=True, ensure_ascii=False)),
                    label,
                )
                if call.signature:
                    lookup("signatures", call.signature, f"signature of call {call.id}")
                recorded = pool["callsById"].get(call.id)
                if recorded is None:
                    missing.append(f"{label}: call id not present in session")
                else:
                    if recorded["name"] != mapped.name:
                        missing.append(
                            f"{label}: session name {recorded['name']!r} != mapped {mapped.name!r}"
                        )
                    if recorded["arguments"] != mapped.arguments:
                        missing.append(f"{label}: session arguments differ from mapped arguments")
                    if call.signature != recorded["signature"]:
                        missing.append(f"{label}: session signature differs")
        elif step.kind == "tool_result" and _normalize(step.text):
            lookup("results", _normalize(step.text), f"tool result step {step.idx}")
        elif step.kind == "system" and _normalize(step.text):
            lookup("results", _normalize(step.text), f"system message step {step.idx}")
        elif step.kind == "checkpoint" and step.summary:
            lookup("summaries", _normalize(step.summary), f"summary at checkpoint {step.idx}")

    return ContentCheck(ok=not missing, checked=counters, missing=missing)


def check_transcript_alignment(conversation: Conversation, session_path: Path, transcript: dict) -> list[str]:
    """Independent source check: session content against the readable transcript mirror.

    `check_content` compares against the intermediate `Step` values, so a decoding bug
    that corrupts both sides equally would go unnoticed. The transcript is a second,
    differently produced rendering of the same conversation. Every tool result, user
    prompt, system notice and checkpoint summary must agree with it.
    """
    user_wrapper = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.DOTALL)
    summary_wrapper = re.compile(r"<summary>(.*)</summary>", re.DOTALL)
    pool = _collect(session_path)
    problems: list[str] = []
    checked = 0
    for step in conversation.steps:
        record = transcript.get(step.idx)
        if record is None:
            continue
        content = record.content or ""
        if step.kind == "tool_result" and content.strip():
            checked += 1
            expected = _normalize(content)
            actual = pool["resultsById"].get(step.result_call_id or "")
            if actual is None:
                problems.append(f"tool result step {step.idx}: not present in session")
            elif actual != expected:
                problems.append(f"tool result step {step.idx}: session text differs from transcript")
        elif step.kind == "user" and content.strip():
            match = user_wrapper.search(content)
            expected = _normalize(match.group(1) if match else content)
            checked += 1
            if expected != _normalize(step.text):
                problems.append(f"user step {step.idx}: extracted text differs from transcript")
        elif step.kind == "system" and content.strip():
            checked += 1
            if _normalize(content) != _normalize(step.text):
                problems.append(f"system step {step.idx}: text differs from transcript")
        elif step.kind == "checkpoint" and content.strip() and step.summary:
            checked += 1
            match = summary_wrapper.search(content)
            if match is None or _normalize(match.group(1)) != _normalize(step.summary):
                problems.append(f"checkpoint step {step.idx}: summary differs from transcript")
        elif step.kind == "planner" and content.strip() and (step.text or "").strip():
            checked += 1
            if _normalize(content) != _normalize(step.text):
                problems.append(f"assistant step {step.idx}: text differs from transcript")
    if not checked:
        problems.append("transcript alignment checked nothing")
    return problems


def check_subagent_children(written: list[Path], tasks=None) -> list[str]:
    problems: list[str] = []
    for index, path in enumerate(written):
        try:
            entries = [
                json.loads(line)
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        except (OSError, json.JSONDecodeError) as exc:
            problems.append(f"{path.name}: unreadable session ({exc})")
            continue
        if not entries:
            problems.append(f"{path.name}: empty session")
            continue
        header = entries[0]
        parent = header.get("parentSession")
        if not parent:
            problems.append(f"{path.name}: no parentSession")
            continue
        if not Path(parent).exists():
            problems.append(f"{path.name}: parentSession does not exist ({parent})")
            continue
        task = tasks[index] if tasks is not None and index < len(tasks) else None
        if task is None:
            continue
        messages = [entry.get("message", {}) for entry in entries if entry.get("type") == "message"]
        roles = [message.get("role") for message in messages]
        if roles != ["user", "assistant"]:
            problems.append(f"{path.name}: expected user+assistant messages, got {roles}")
            continue
        user = messages[0]
        assistant = messages[1]
        if task.brief is not None and user.get("content") != task.brief:
            problems.append(f"{path.name}: brief text differs from task-{task.task_number}")
        assistant_text = "".join(
            block.get("text", "") for block in assistant.get("content") or [] if block.get("type") == "text"
        )
        if assistant_text != task.log_text:
            problems.append(f"{path.name}: task log text differs from task-{task.task_number}.log")
        provenance = next(
            (entry for entry in entries if entry.get("type") == "custom" and entry.get("customType") == "agy.subagent"),
            None,
        )
        if provenance is None:
            problems.append(f"{path.name}: missing agy.subagent provenance entry")
        elif provenance.get("data", {}).get("logBytes") != task.log_bytes:
            problems.append(f"{path.name}: provenance logBytes differs from task log size")
    return problems


def check_lineage(conversation: Conversation, session_path: Path) -> list[str]:
    """A nested Antigravity conversation must point at its converted parent session."""
    parent_id = conversation.provenance.get("parentConversationId")
    if not parent_id:
        return []
    try:
        header = json.loads(session_path.read_text(encoding="utf-8").splitlines()[0])
    except (OSError, json.JSONDecodeError, IndexError) as exc:
        return [f"{session_path.name}: unreadable header ({exc})"]
    parent_session = header.get("parentSession")
    if not parent_session:
        return [f"{session_path.name}: missing parentSession for {parent_id}"]
    parent_path = Path(parent_session)
    if not parent_path.is_file():
        return [f"{session_path.name}: parentSession does not exist ({parent_session})"]
    try:
        parent_header = json.loads(parent_path.read_text(encoding="utf-8").splitlines()[0])
    except (OSError, json.JSONDecodeError, IndexError) as exc:
        return [f"{session_path.name}: unreadable parent header ({exc})"]
    if parent_header.get("id") != parent_id:
        return [f"{session_path.name}: parentSession id {parent_header.get('id')} != {parent_id}"]
    return []

def check_edit_diffs(conversation: Conversation, session_path: Path, min_step: int = 0) -> list[str]:
    """Every migrated edit result must carry a Pi-renderable diff with its content.

    `min_step` scopes the check to steps imported by the current run: a merged session
    keeps entries written by older builds, which this build would render differently.
    """
    calls = {call.id: call for step in conversation.steps for call in step.calls if call.id}
    details_by_call: dict[str, dict] = {}
    try:
        lines = session_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return [f"unreadable session for edit diffs: {exc}"]
    for line in lines:
        if not line.strip():
            continue
        entry = json.loads(line)
        if entry.get("type") == "message" and entry.get("message", {}).get("role") == "toolResult":
            details = entry["message"].get("details") or {}
            details_by_call[entry["message"].get("toolCallId")] = details

    problems: list[str] = []
    for step in conversation.steps:
        if step.kind != "tool_result" or step.idx < min_step:
            continue
        call = calls.get(step.result_call_id or "")
        if call is None:
            continue
        mapped = map_call(call, True)
        if mapped.name != "edit":
            # `write_file` also records FileEdit lines (the whole file as additions), but
            # Pi's write tool has no diff details, so there is nothing to compare.
            continue
        edits = mapped.arguments.get("edits")
        edit_list = edits if isinstance(edits, list) else None
        if not edits_have_change(step.file_edits, edit_list):
            continue
        details = details_by_call.get(step.result_call_id or "") or {}
        diff = details.get("diff")
        if not isinstance(diff, str) or not diff.strip():
            problems.append(f"edit step {step.idx}: no Pi diff in tool result")
            continue
        if not details.get("patch"):
            problems.append(f"edit step {step.idx}: no unified patch")
        source = ((details.get("agy") or {}).get("editDiffSource"))
        if source == "fileEdit":
            changed_lines = [
                line.get("text") or ""
                for entry in step.file_edits
                for line in entry.get("lines") or []
                if line.get("type") in (1, 2) and (line.get("text") or "").strip()
            ]
            if any(line not in diff for line in changed_lines):
                problems.append(f"edit step {step.idx}: a changed line is missing from the Pi diff")
        else:
            for edit in edits or []:
                for key in ("oldText", "newText"):
                    value = edit.get(key)
                    if not isinstance(value, str):
                        continue
                    for changed_line in value.splitlines():
                        if changed_line.strip() and changed_line not in diff:
                            problems.append(
                                f"edit step {step.idx}: {key} content is missing from the Pi diff"
                            )
                            break
                    else:
                        continue
                    break
    return problems
