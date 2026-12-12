"""Readers: Antigravity SQLite steps + readable transcript mirror -> `Step` values.

The database is authoritative for structure, thinking text, tool arguments, tool
results and opaque thought-signature bytes. `transcript_full.jsonl` supplies exact
timestamps, per-turn model ids, token usage, media references and the checkpoint
resume wrapper (and is the only source for checkpoints whose DB payload was pruned).
"""

import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import protobuf
from .model import Call, ImageRef, Step, Usage
from .store import brain_dir

STEP_USER = 14
STEP_PLANNER = 15
STEP_NOTICE = 17
STEP_CHECKPOINT = 23
STEP_SYSTEM = 101
STEP_TOOL_RESULT = 132

STATUS_DONE = 3
STATUS_DONE_HISTORICAL = 5
STATUS_INTERRUPTED = 6
STATUS_ERROR = 7

SUMMARY_PATTERN = re.compile(r"<summary>(.*)</summary>", re.DOTALL)


@dataclass
class TranscriptRecord:
    step_index: int
    type: str
    status: str
    created_at: str | None
    model: str | None
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    thinking: str | None
    content: str | None
    media: list[ImageRef] = field(default_factory=list)
    tool_calls: list[tuple[str, dict]] = field(default_factory=list)


def load_transcript(path: Path, root: Path | None = None) -> dict[int, TranscriptRecord]:
    records: dict[int, TranscriptRecord] = {}
    if not path.exists():
        return records
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            continue
        index = raw.get("step_index")
        if not isinstance(index, int):
            continue
        media: list[ImageRef] = []
        for item in raw.get("media") or []:
            if not isinstance(item, dict):
                continue
            uri = item.get("uri") or ""
            mime = item.get("mime_type") or "application/octet-stream"
            path_text = uri[len("file:///"):] if uri.startswith("file:///") else uri
            if path_text:
                media.append(ImageRef(path=path_text, mime_type=mime))
        records[index] = TranscriptRecord(
            step_index=index,
            type=str(raw.get("type") or ""),
            status=str(raw.get("status") or ""),
            created_at=raw.get("created_at"),
            model=raw.get("model"),
            input_tokens=raw.get("input_tokens"),
            output_tokens=raw.get("output_tokens"),
            cache_read_tokens=raw.get("cache_read_tokens"),
            thinking=raw.get("thinking"),
            content=raw.get("content"),
            media=media,
            tool_calls=_transcript_calls(raw.get("tool_calls")),
        )
    return records


def _transcript_calls(raw_calls: object) -> list[tuple[str, dict]]:
    calls: list[tuple[str, dict]] = []
    if not isinstance(raw_calls, list):
        return calls
    for item in raw_calls:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        args = item.get("args")
        if not isinstance(name, str):
            continue
        calls.append((name, args if isinstance(args, dict) else {}))
    return calls


def _call_from_payload(raw: bytes) -> Call | None:
    fields = protobuf.safe_parse(raw)
    call_id = protobuf.text_or_none(fields, 1) or ""
    name = protobuf.text_or_none(fields, 2) or ""
    args_text = protobuf.text_or_none(fields, 3) or "{}"
    signature = protobuf.first_bytes(fields, 7)
    if not call_id and not name:
        return None
    try:
        arguments = json.loads(args_text) if args_text.strip() else {}
    except json.JSONDecodeError:
        arguments = {"_raw": args_text}
    if not isinstance(arguments, dict):
        arguments = {"_value": arguments}
    return Call(id=call_id, name=name, arguments=arguments, signature=signature)


def _tool_result_call_ref(metadata: bytes | None) -> tuple[str | None, str | None]:
    """A generic-tool step repeats the linked call in metadata field 4."""
    if not metadata:
        return None, None
    meta = protobuf.safe_parse(metadata)
    for value in protobuf.all_bytes(meta, 4):
        nested = protobuf.safe_parse(value)
        call_id = protobuf.text_or_none(nested, 1)
        name = protobuf.text_or_none(nested, 2)
        if call_id or name:
            return call_id, name
    return None, None


def _decode_generic_tool(payload: bytes) -> tuple[str | None, list[tuple[str, str]]]:
    """Return (result text, argument map entries) from a generic-tool payload."""
    fields = protobuf.safe_parse(payload)
    result: str | None = None
    result_raw = protobuf.first_bytes(fields, 2)
    if result_raw is not None:
        result = protobuf.text_or_none(protobuf.safe_parse(result_raw), 1) or result_raw.decode(
            "utf-8", "replace"
        )
    args: list[tuple[str, str]] = []
    for entry_raw in protobuf.all_bytes(fields, 1):
        entry = protobuf.safe_parse(entry_raw)
        key = protobuf.text_or_none(entry, 1) or ""
        value_raw = protobuf.first_bytes(entry, 2)
        value = value_raw.decode("utf-8", "replace") if value_raw is not None else ""
        if key:
            args.append((key, value))
    return result, args


def _checkpoint_summary(payload: bytes) -> tuple[str | None, dict[int, list[int | bytes]]]:
    fields = protobuf.safe_parse(payload)
    checkpoint = protobuf.safe_parse(protobuf.first_bytes(fields, 30) or b"")
    text = protobuf.text_or_none(checkpoint, 5)
    if text is None:
        return None, checkpoint
    match = SUMMARY_PATTERN.search(text)
    return (match.group(1).strip() if match else text.strip()), checkpoint


def _usage_from(record: TranscriptRecord | None) -> Usage | None:
    if record is None:
        return None
    if record.input_tokens is None and record.output_tokens is None and record.cache_read_tokens is None:
        return None
    return Usage(
        input=int(record.input_tokens or 0),
        output=int(record.output_tokens or 0),
        cache_read=int(record.cache_read_tokens or 0),
    )


def read_steps(
    snapshot_db: Path,
    transcript: dict[int, TranscriptRecord],
    conversation_id: str,
    root: Path,
) -> tuple[list[Step], dict[str, int]]:
    """Decode every step row into a `Step`. Returns (steps, statistics)."""
    con = sqlite3.connect(f"file:{snapshot_db.as_posix()}?mode=ro", uri=True)
    steps: list[Step] = []
    stats = {"rows": 0, "undecodable": 0, "unknown_types": 0}
    try:
        rows = con.execute(
            "select idx, step_type, status, metadata, step_payload, error_details"
            " from steps order by idx"
        ).fetchall()
    finally:
        con.close()

    for idx, step_type, status, metadata, payload, error_details in rows:
        stats["rows"] += 1
        payload = bytes(payload or b"")
        metadata = bytes(metadata or b"")
        record = transcript.get(idx)
        step = Step(idx=idx, kind="unknown", status=int(status or 0), raw_type=int(step_type or 0))
        if record is not None:
            step.created_at = record.created_at
            if record.model:
                step.model = record.model
            step.usage = _usage_from(record)
            step.images = list(record.media)

        try:
            if step_type == STEP_USER:
                fields = protobuf.safe_parse(payload)
                user = protobuf.safe_parse(protobuf.first_bytes(fields, 19) or b"")
                text = protobuf.text_or_none(user, 2) or protobuf.text_or_none(user, 3)
                step.kind = "user"
                step.text = text if text is not None else (record.content if record else None)
            elif step_type == STEP_PLANNER:
                fields = protobuf.safe_parse(payload)
                planner = protobuf.safe_parse(protobuf.first_bytes(fields, 20) or b"")
                step.kind = "planner"
                step.text = protobuf.text_or_none(planner, 1)
                step.thinking = protobuf.text_or_none(planner, 3)
                step.message_id = protobuf.text_or_none(planner, 6) or protobuf.text_or_none(planner, 15)
                calls = []
                for raw_call in protobuf.all_bytes(planner, 7):
                    call = _call_from_payload(raw_call)
                    if call is not None:
                        calls.append(call)
                step.calls = calls
                if not step.text and record is not None and record.content:
                    # Pruned payload: fall back to the readable mirror for visible text.
                    step.text = record.content if record.type == "PLANNER_RESPONSE" else step.text
                if not step.thinking and record is not None and record.thinking:
                    step.thinking = record.thinking
                if status == STATUS_ERROR:
                    error = protobuf.text_or_none(protobuf.safe_parse(error_details or b""), 24)
                    step.error_message = error or (record.content if record else None)
            elif step_type == STEP_TOOL_RESULT:
                fields = protobuf.safe_parse(payload)
                result_text, args = _decode_generic_tool(protobuf.first_bytes(fields, 140) or b"")
                step.kind = "tool_result"
                step.result_call_id, step.result_call_name = _tool_result_call_ref(metadata)
                step.text = result_text
                step.is_error = status in (STATUS_INTERRUPTED, STATUS_ERROR)
                if step.text is None and record is not None:
                    step.text = record.content
                if args and not step.result_call_name:
                    for key, value in args:
                        if key.lower() in ("path", "commandline", "toolsummary"):
                            step.result_call_name = step.result_call_name or ""
                if record is not None:
                    step.is_error = step.is_error or record.status not in ("DONE", "")
            elif step_type == STEP_SYSTEM:
                step.kind = "system"
                step.text = record.content if record else None
            elif step_type == STEP_NOTICE:
                fields = protobuf.safe_parse(payload)
                step.kind = "notice"
                step.text = protobuf.text_or_none(fields, 24) or (
                    record.content if record else None
                )
            elif step_type == STEP_CHECKPOINT:
                step.kind = "checkpoint"
                summary, inner = _checkpoint_summary(payload)
                if summary is not None:
                    step.summary = summary
                    step.summary_source = "db"
                elif record is not None and record.content:
                    match = SUMMARY_PATTERN.search(record.content)
                    step.wrapper = record.content
                    if match:
                        step.summary = match.group(1).strip()
                        step.summary_source = "transcript"
                if record is not None and record.content and step.wrapper is None:
                    step.wrapper = record.content
                if step.usage is not None:
                    step.tokens_before = step.usage.input + step.usage.cache_read
                    step.tokens_before_source = "recorded"
                carried = len(protobuf.all_bytes(inner, 14))
                if carried:
                    step.error_message = None
                    stats.setdefault("checkpoint_media_refs", 0)
                    stats["checkpoint_media_refs"] = stats.get("checkpoint_media_refs", 0) + carried
            else:
                stats["unknown_types"] += 1
                step.kind = "unknown"
                step.text = record.content if record else None
        except protobuf.ProtobufError:
            stats["undecodable"] += 1
            step.kind = "unknown"

        steps.append(step)

    return steps, stats


def link_tool_results(
    steps: list[Step], transcript: dict[int, TranscriptRecord]
) -> tuple[list[Step], dict[str, int]]:
    """Pair each tool result with its call, rebuilding calls whose payload was pruned.

    Antigravity prunes older planner payloads but keeps the generic-tool steps, whose
    metadata still names the answered call. Results follow their calls in order, so a
    missing call is rebuilt from that metadata plus the transcript's `tool_calls` entry
    (name and arguments) instead of being invented from nothing.
    """
    stats = {
        "recovered_calls": 0,
        "recovered_arguments": 0,
        "orphan_results": 0,
        "unanswered_calls": 0,
    }
    handled_results: set[int] = set()
    index = 0
    total = len(steps)

    while index < total:
        step = steps[index]
        if step.kind != "planner":
            index += 1
            continue

        run: list[Step] = []
        cursor = index + 1
        while cursor < total and steps[cursor].kind == "tool_result":
            run.append(steps[cursor])
            cursor += 1

        record = transcript.get(step.idx)
        transcript_calls = record.tool_calls if record else []
        db_calls = step.calls
        resolved: list[Call] = []

        for position, result in enumerate(run):
            if position < len(db_calls):
                call = db_calls[position]
                if not call.id and result.result_call_id:
                    call.id = result.result_call_id
                resolved.append(call)
                continue
            name = result.result_call_name or (
                transcript_calls[position][0] if position < len(transcript_calls) else ""
            )
            arguments = transcript_calls[position][1] if position < len(transcript_calls) else {}
            call = Call(
                id=result.result_call_id or f"agy_call_{step.idx}_{position}",
                name=name or "unknown_tool",
                arguments=dict(arguments),
                recovered=True,
            )
            stats["recovered_calls"] += 1
            if arguments:
                stats["recovered_arguments"] += 1
            resolved.append(call)

        step.calls = resolved + db_calls[len(run):]
        stats["unanswered_calls"] += len(db_calls) - len(run) if len(db_calls) > len(run) else 0
        for position, result in enumerate(run):
            result.result_call_id = resolved[position].id
            result.result_call_name = resolved[position].name
            handled_results.add(result.idx)
        index = cursor

    # Results that no planner step precedes (truncated history, killed tasks).
    for step in steps:
        if step.kind != "tool_result" or step.idx in handled_results:
            continue
        stats["orphan_results"] += 1
        previous = None
        for candidate in reversed(steps[: steps.index(step)]):
            if candidate.kind == "planner":
                previous = candidate
                break
        call = Call(
            id=step.result_call_id or f"agy_result_{step.idx}",
            name=step.result_call_name or "unknown_tool",
            arguments={},
            synthetic=True,
        )
        if previous is not None:
            previous.calls.append(call)
            step.result_call_id = call.id
            step.result_call_name = call.name
        else:
            step.kind = "unknown"

    return steps, stats


def conversation_first_timestamp(transcript: dict[int, TranscriptRecord]) -> str | None:
    for index in sorted(transcript):
        record = transcript[index]
        if record.created_at:
            return record.created_at
    return None


def task_log_dir(root: Path, conversation_id: str) -> Path:
    return brain_dir(root, conversation_id) / "tasks"
