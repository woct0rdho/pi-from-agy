"""Subagent tasks -> child Pi sessions linked to the parent through `parentSession`.

Antigravity spawns background tasks whose result arrives as a `SYSTEM_MESSAGE` and
whose output is written to `brain/<conversation>/.system_generated/tasks/task-<n>.log`.
The task number matches the step index that launched it, which is how the brief is
recovered without inventing anything.
"""

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

from .model import Conversation, Counters
from .pi_writer import (
    API,
    PROVIDER,
    conversation_stamp,
    epoch_ms,
    read_sidecar,
    serialize_entries,
    split_model,
)

# Antigravity task logs are model output and can be tens of megabytes. Preserve
# them whole. Only guard against a pathological file that would blow up a session.
MAX_LOG_CHARS = 50_000_000


@dataclass
class SubagentTask:
    task_number: int
    log_path: Path
    brief: str | None
    brief_source: str
    result_text: str
    log_text: str
    log_bytes: int = 0
    truncated: bool = False


def _brief_for_task(conversation: Conversation, task_number: int) -> tuple[str | None, str]:
    """Find what the subagent was asked to do, from recorded data only."""
    for step in conversation.steps:
        if step.idx != task_number:
            continue
        for call in step.calls:
            text = _call_brief(call.arguments)
            if text:
                return text, f"tool call at step {task_number} ({call.name})"
        if step.calls:
            call = step.calls[0]
            rendered = json.dumps(call.arguments, ensure_ascii=False, indent=1)
            return (
                f"{call.name} arguments:\n{rendered}",
                f"tool call arguments at step {task_number} ({call.name})",
            )
        if step.text:
            return step.text, f"assistant text at step {task_number}"
        if step.thinking:
            return step.thinking, f"assistant thinking at step {task_number}"
    marker = f"task-{task_number}"
    for step in conversation.steps:
        if step.kind == "system" and step.text and marker in step.text:
            return step.text, f"system message at step {step.idx}"
        if step.kind == "user" and step.text and marker in step.text:
            return step.text, f"user message at step {step.idx}"
    return None, "none"


def _call_brief(arguments: dict) -> str | None:
    for key in ("CommandLine", "command", "Prompt", "prompt", "Message", "message", "Task", "task"):
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def collect_tasks(
    conversation: Conversation, task_log_paths: list[Path], counters: Counters
) -> list[SubagentTask]:
    tasks: list[SubagentTask] = []
    for path in task_log_paths:
        stem = path.stem
        digits = "".join(ch for ch in stem if ch.isdigit())
        if not digits:
            counters.drop("task log without numeric id")
            continue
        task_number = int(digits)
        try:
            log_bytes = path.stat().st_size
            log_text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            counters.drop("unreadable task log")
            continue
        truncated = False
        if len(log_text) > MAX_LOG_CHARS:
            counters.note(f"task-{task_number} log truncated to {MAX_LOG_CHARS} chars")
            log_text = log_text[:MAX_LOG_CHARS]
            truncated = True
        brief, source = _brief_for_task(conversation, task_number)
        if brief is None:
            counters.drop("subagent brief not recoverable (child session uses the log only)")
        tasks.append(
            SubagentTask(
                task_number=task_number,
                log_path=path,
                brief=brief,
                brief_source=source,
                result_text=_result_for_task(conversation, task_number) or "",
                log_text=log_text,
                log_bytes=log_bytes,
                truncated=truncated,
            )
        )
    return tasks


def _result_for_task(conversation: Conversation, task_number: int) -> str | None:
    marker = f"/task-{task_number}\""
    for step in conversation.steps:
        if step.kind == "system" and step.text and marker in step.text:
            return step.text
    return None


def child_session_path(parent_path: Path, task_number: int) -> Path:
    return parent_path.with_name(f"{parent_path.stem}_subagent-task-{task_number}.jsonl")


def reconcile_child(path: Path, data: bytes, recorded: dict | None) -> str | None:
    """Write a child session unless Pi has continued it. Returns the state, or None on conflict."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".jsonl.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        return "created"
    existing = path.read_bytes()
    if existing == data:
        return "unchanged"
    if recorded and recorded.get("sha256") == hashlib.sha256(existing).hexdigest():
        # The file is still exactly what we wrote, so it is safe to regenerate.
        tmp = path.with_suffix(".jsonl.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        return "updated"
    return None


def write_subagent_sessions(
    conversation: Conversation,
    tasks: list[SubagentTask],
    parent_path: Path,
    counters: Counters,
) -> tuple[dict[int, Path], list[str]]:
    """Write one child session per task log. Returns task number -> path, plus problems."""
    written: dict[int, Path] = {}
    problems: list[str] = []
    recorded = (read_sidecar(parent_path) or {}).get("children") or {}
    runtime_model = next((step.model for step in conversation.steps if step.model), None)
    model_id, level = split_model(runtime_model)
    for task in tasks:
        path = child_session_path(parent_path, task.task_number)
        start = conversation_stamp(conversation)
        header = {
            "type": "session",
            "version": 3,
            "id": f"agy-subagent-{conversation.id[:8]}-task-{task.task_number}",
            "timestamp": start,
            "cwd": conversation.cwd,
            "parentSession": str(parent_path),
        }
        name = f"subagent task-{task.task_number}"
        entries = [
            header,
            {"type": "session_info", "name": name, "timestamp": start},
            {
                "type": "custom",
                "customType": "agy.subagent",
                "data": {
                    "conversationId": conversation.id,
                    "taskId": f"{conversation.id}/task-{task.task_number}",
                    "logPath": str(task.log_path),
                    "logBytes": task.log_bytes,
                    "logChars": len(task.log_text),
                    "truncated": task.truncated,
                    "briefSource": task.brief_source,
                    "result": task.result_text,
                },
                "timestamp": start,
            },
        ]
        if model_id:
            entries.append(
                {"type": "model_change", "provider": PROVIDER, "modelId": model_id, "timestamp": start}
            )
        brief = task.brief or f"Antigravity subagent task-{task.task_number} (brief not recorded)."
        entries.append(
            {
                "type": "message",
                "timestamp": start,
                "message": {"role": "user", "content": brief, "timestamp": epoch_ms(start)},
            }
        )
        entries.append(
            {
                "type": "message",
                "timestamp": start,
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": task.log_text}],
                    "api": API,
                    "provider": PROVIDER,
                    "model": model_id or "unknown",
                    **({"responseModel": runtime_model} if runtime_model else {}),
                    **({"thinkingLevel": level} if level else {}),
                    "usage": {
                        "input": 0,
                        "output": 0,
                        "cacheRead": 0,
                        "cacheWrite": 0,
                        "totalTokens": 0,
                        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
                    },
                    "stopReason": "stop",
                    "timestamp": epoch_ms(start),
                },
            }
        )

        parent: str | None = None
        for index, entry in enumerate(entries):
            if entry["type"] == "session":
                continue
            entry_id = f"{index:08x}"
            entry["id"] = entry_id
            entry["parentId"] = parent
            parent = entry_id
        ordered = [entries[0]] + [
            {k: e[k] for k in ("type", "id", "parentId", *e.keys()) if k in e} for e in entries[1:]
        ]
        data = serialize_entries(ordered)
        state = reconcile_child(path, data, recorded.get(str(task.task_number)))
        if state is None:
            problems.append(
                f"subagent task-{task.task_number}: the child session was changed in Pi, so it was left untouched"
            )
            written[task.task_number] = path
            continue
        if state in ("unchanged",):
            counters.drop("subagent child session unchanged")
            written[task.task_number] = path
            continue
        written[task.task_number] = path
        counters.convert("subagent_sessions")
    return written, problems


def subagent_manifest(tasks: list[SubagentTask], written: dict[int, Path]) -> list[dict]:
    return [
        {
            "taskNumber": task.task_number,
            "logPath": str(task.log_path),
            "briefSource": task.brief_source,
            "hasBrief": task.brief is not None,
            "logChars": len(task.log_text),
            "logBytes": task.log_bytes,
            "truncated": task.truncated,
            "childSession": str(written[task.task_number]) if task.task_number in written else None,
        }
        for task in tasks
    ]
