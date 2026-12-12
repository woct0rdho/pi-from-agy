"""Readers: Antigravity SQLite steps + readable transcript mirror -> `Step` values.

The database is authoritative for structure, thinking text, tool arguments and
opaque thought-signature bytes. `transcript_full.jsonl` supplies exact timestamps,
per-turn model ids, token usage, media references and the checkpoint resume wrapper,
and its rendered text is preferred for tool results and system messages because newer
stores nest the DB result envelope in protobuf framing that a raw decode leaks. The
transcript is also the only source for checkpoints whose DB payload was pruned.
"""

import base64
import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import protobuf
from .model import Call, ImageRef, Step, Usage
from .store import brain_dir, step_output_files, uri_to_path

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
    errors: list[str] = field(default_factory=list)
    media: list[ImageRef] = field(default_factory=list)
    tool_calls: list[tuple[str, dict]] = field(default_factory=list)


def load_transcript(path: Path, root: Path | None = None) -> dict[int, TranscriptRecord]:
    records: dict[int, TranscriptRecord] = {}
    if not path.exists():
        return records
    # Transcript files can be hundreds of megabytes for long sessions. Stream them.
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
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
                path_text = uri_to_path(uri)
                if path_text:
                    media.append(ImageRef(path=path_text, mime_type=mime))
            previous = records.get(index)
            errors = list(previous.errors) if previous else []
            if raw.get("error"):
                errors.append(str(raw["error"]))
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
                errors=errors,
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
    """Return (result text, argument map entries) from a generic-tool payload.

    Older stores put the result text in `f140.f2.f1`. Newer ones nest the structured
    result several levels deep (`f2.f3.f10.f3...`), where a naive raw decode leaks
    protobuf framing. `reader.read_steps` prefers the transcript's rendered content
    when it exists. This function is the fallback for stores without a transcript.
    """
    fields = protobuf.safe_parse(payload)
    result: str | None = None
    result_raw = protobuf.first_bytes(fields, 2)
    if result_raw is not None:
        result = protobuf.text_or_none(protobuf.safe_parse(result_raw), 1)
        if result is None:
            # Structured result shape. The visible output is the longest text leaf
            # below the metadata envelope. Prefer it over protobuf framing bytes.
            result = _deepest_text(result_raw)
    args: list[tuple[str, str]] = []
    for entry_raw in protobuf.all_bytes(fields, 1):
        entry = protobuf.safe_parse(entry_raw)
        key = protobuf.text_or_none(entry, 1) or ""
        value_raw = protobuf.first_bytes(entry, 2)
        value = value_raw.decode("utf-8", "replace") if value_raw is not None else ""
        if key:
            args.append((key, value))
    return result, args


def _deepest_text(buf: bytes, depth: int = 0) -> str | None:
    """Find the longest human-readable leaf in a nested generic-tool result."""
    if depth > 6:
        return None
    parsed = protobuf.safe_parse(buf)
    if not parsed:
        return None
    best: str | None = None
    for value in parsed.values():
        for item in value:
            if not isinstance(item, (bytes, bytearray)):
                continue
            raw = bytes(item)
            nested = protobuf.safe_parse(raw)
            candidate = _deepest_text(raw, depth + 1) if nested else None
            if candidate is None:
                text = raw.decode("utf-8", "replace")
                if _looks_like_text(text):
                    candidate = text
            if candidate and (best is None or len(candidate) > len(best)):
                best = candidate
    if best is None:
        text = buf.decode("utf-8", "replace")
        if _looks_like_text(text):
            best = text
    return best


def _looks_like_text(text: str) -> bool:
    if not text.strip():
        return False
    if "\ufffd" in text:
        return False
    sample = text[:400]
    printable = sum(1 for ch in sample if ch.isprintable() or ch in "\n\r\t")
    return printable / len(sample) >= 0.9


def _decode_user_text(user: dict[int, list[int | bytes]]) -> str | None:
    """Extract the visible user text from a `f19` payload.

    `f19.f2` is plain visible text when present. Some stores only keep `f19.f3`,
    which is a one-field wrapper around that same text (`0a <len> <text>`).
    Decoding the wrapper itself would prepend framing bytes to every prompt.
    """
    text = protobuf.text_or_none(user, 2)
    if text is not None and text.strip():
        return text
    raw = protobuf.first_bytes(user, 3)
    if raw is not None:
        nested = protobuf.safe_parse(raw)
        if set(nested.keys()) == {1}:
            inner = protobuf.first_bytes(nested, 1)
            if inner is not None:
                candidate = inner.decode("utf-8", "replace")
                if candidate.strip():
                    return candidate
        decoded = raw.decode("utf-8", "replace")
        if _looks_like_text(decoded):
            return decoded
    return text


def _checkpoint_summary(payload: bytes) -> tuple[str | None, dict[int, list[int | bytes]]]:
    fields = protobuf.safe_parse(payload)
    checkpoint = protobuf.safe_parse(protobuf.first_bytes(fields, 30) or b"")
    text = protobuf.text_or_none(checkpoint, 5)
    if text is None:
        return None, checkpoint
    match = SUMMARY_PATTERN.search(text)
    return (match.group(1).strip() if match else text.strip()), checkpoint


def _checkpoint_artifacts(inner: dict[int, list[int | bytes]]) -> list[dict]:
    """Decode `f30.f14` artifact references carried by a checkpoint."""
    artifacts: list[dict] = []
    for raw in protobuf.all_bytes(inner, 14):
        ref = protobuf.safe_parse(raw)
        uri = protobuf.text_or_none(ref, 3)
        path = uri_to_path(uri) if uri else None
        size = None
        if path:
            try:
                size = Path(path).stat().st_size
            except OSError:
                path = None
        artifacts.append(
            {
                "name": protobuf.text_or_none(ref, 1),
                "uri": uri,
                "path": path,
                "description": _artifact_description(ref),
                "bytes": size,
            }
        )
    return artifacts


def _artifact_description(ref: dict[int, list[int | bytes]]) -> str | None:
    raw = protobuf.first_bytes(ref, 6)
    if raw is None:
        return None
    nested = protobuf.safe_parse(raw)
    return (
        protobuf.text_or_none(nested, 2)
        or protobuf.text_or_none(nested, 1)
        or raw.decode("utf-8", "replace")
    )


def _decode_notice(payload: bytes) -> tuple[str | None, str | None, int | None]:
    """Decode a `step_type 17` notice (`f24.f3` = message, short/full text, code)."""
    fields = protobuf.safe_parse(payload)
    raw = protobuf.first_bytes(fields, 24)
    if raw is None:
        return None, None, None
    outer = protobuf.safe_parse(raw)
    detail_raw = protobuf.first_bytes(outer, 3)
    detail = protobuf.safe_parse(detail_raw or b"")
    short = protobuf.text_or_none(detail, 1)
    error = protobuf.text_or_none(detail, 2)
    full = protobuf.text_or_none(detail, 3)
    text = short or error or full
    if text is None:
        decoded = raw.decode("utf-8", "replace")
        if _looks_like_text(decoded):
            text = decoded
    return text, full or error, protobuf.first_int(detail, 7)


def _decode_file_edits(payload: bytes) -> list[dict]:
    """Decode the FileEdit diff agy records inside a generic-tool result.

    Newer results carry `f140.f2.f6`, a typed `exa.cortex.core.tools.FileEdit`:
    f2.f2 is the path and f2.f3.f3 is a line list where type 1 = added line,
    2 = removed line, 3 = unchanged context. The line list is written in file
    order with added lines inserted, so it reconstructs both sides exactly.
    """
    fields = protobuf.safe_parse(payload)
    outer = protobuf.safe_parse(protobuf.first_bytes(fields, 2) or b"")
    edits: list[dict] = []
    for raw in protobuf.all_bytes(outer, 6):
        envelope = protobuf.safe_parse(raw)
        kind = protobuf.text_or_none(envelope, 1)
        if kind != "type.googleapis.com/exa.cortex.core.tools.FileEdit":
            continue
        body = protobuf.safe_parse(protobuf.first_bytes(envelope, 2) or b"")
        path = protobuf.text_or_none(body, 2)
        edit = protobuf.safe_parse(protobuf.first_bytes(body, 3) or b"")
        lines_message = protobuf.safe_parse(protobuf.first_bytes(edit, 3) or b"")
        lines = []
        for line_raw in protobuf.all_bytes(lines_message, 3):
            line = protobuf.safe_parse(line_raw)
            kind_number = protobuf.first_int(line, 2)
            text = protobuf.text_or_none(line, 1) or ""
            if kind_number in (1, 2, 3):
                lines.append({"type": kind_number, "text": text})
        if not lines:
            continue
        counts = protobuf.safe_parse(protobuf.first_bytes(body, 4) or b"")
        edits.append(
            {
                "path": path,
                "lineCount": protobuf.first_int(edit, 2),
                "added": protobuf.first_int(counts, 1),
                "removed": protobuf.first_int(counts, 2),
                "lines": lines,
            }
        )
    return edits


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
    output_files = step_output_files(root, conversation_id)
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
            step.transcript_errors = list(record.errors)

        try:
            if step_type == STEP_USER:
                fields = protobuf.safe_parse(payload)
                user = protobuf.safe_parse(protobuf.first_bytes(fields, 19) or b"")
                text = _decode_user_text(user)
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
                # The transcript stores what the model actually saw. Newer stores wrap
                # the DB result in nested protobuf. Trusting it over the rendered text
                # would put framing bytes into the migrated conversation.
                step.text = record.content if record is not None and (record.content or "").strip() else result_text
                step.file_edits = _decode_file_edits(protobuf.first_bytes(fields, 140) or b"")
                output = output_files.get(idx)
                if output is not None:
                    step.output_path = str(output)
                    try:
                        step.output_bytes = output.stat().st_size
                    except OSError:
                        step.output_path = None
                step.is_error = status in (STATUS_INTERRUPTED, STATUS_ERROR)
                if step.text is None and record is not None:
                    step.text = record.content
                if args and not step.result_call_name:
                    for key, value in args:
                        if key.lower() in ("path", "commandline", "toolsummary"):
                            step.result_call_name = step.result_call_name or ""
                if record is not None:
                    # A background task that was successfully started is still RUNNING in
                    # the transcript but done in the DB. It is not an error. ERROR and
                    # CANCELED are the only transcript states that imply failure.
                    step.is_error = step.is_error or record.status in ("ERROR", "CANCELED")
            elif step_type == STEP_SYSTEM:
                step.kind = "system"
                step.text = record.content if record else None
            elif step_type == STEP_NOTICE:
                fields = protobuf.safe_parse(payload)
                step.kind = "notice"
                step.text, step.notice_detail, step.notice_code = _decode_notice(payload)
                if step.text is None and record is not None:
                    step.text = record.content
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
                step.artifacts = _checkpoint_artifacts(inner)
                if step.usage is not None:
                    step.tokens_before = step.usage.input + step.usage.cache_read
                    step.tokens_before_source = "recorded"
                carried = len(protobuf.all_bytes(inner, 14))
                if carried:
                    step.error_message = None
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
    positions = {step.idx: position for position, step in enumerate(steps)}
    for step in steps:
        if step.kind != "tool_result" or step.idx in handled_results:
            continue
        stats["orphan_results"] += 1
        previous = None
        for candidate in reversed(steps[: positions[step.idx]]):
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


def read_lineage(snapshot_db: Path) -> dict:
    """Read the small lineage/workspace tables of a conversation database.

    These carry branch parent references, the trajectory identity, and the workspace
    git state. They are provenance, not conversation context.
    """
    con = sqlite3.connect(f"file:{snapshot_db.as_posix()}?mode=ro", uri=True)
    try:
        tables = {
            row[0]
            for row in con.execute("select name from sqlite_master where type='table'")
        }
        lineage: dict = {}
        if "parent_references" in tables:
            refs = []
            for idx, data in con.execute("select idx, data from parent_references order by idx"):
                fields = protobuf.safe_parse(bytes(data or b""))
                refs.append(
                    {
                        "index": idx,
                        "parentTrajectoryId": protobuf.text_or_none(fields, 1),
                        "parentStepIndex": protobuf.first_int(fields, 2),
                        "parentStepType": protobuf.first_int(fields, 3),
                        "referenceType": protobuf.first_int(fields, 4),
                        "flag": protobuf.first_int(fields, 5),
                        "conversationId": protobuf.text_or_none(fields, 6),
                    }
                )
            if refs:
                lineage["parentReferences"] = refs
        if "trajectory_meta" in tables:
            row = con.execute(
                "select trajectory_id, cascade_id, trajectory_type, source from trajectory_meta limit 1"
            ).fetchone()
            if row:
                lineage["trajectory"] = {
                    "trajectoryId": row[0],
                    "cascadeId": row[1],
                    "type": row[2],
                    "source": row[3],
                }
        if "trajectory_metadata_blob" in tables:
            workspaces = []
            for blob_id, data in con.execute("select id, data from trajectory_metadata_blob"):
                raw = bytes(data or b"")
                entry: dict = {"id": blob_id, "rawBase64": base64.b64encode(raw).decode("ascii")}
                fields = protobuf.safe_parse(raw)
                workspace = protobuf.safe_parse(protobuf.first_bytes(fields, 1) or b"")
                if workspace:
                    git = protobuf.safe_parse(protobuf.first_bytes(workspace, 3) or b"")
                    entry.update(
                        {
                            "workspaceUri": protobuf.text_or_none(workspace, 1),
                            "rootUri": protobuf.text_or_none(workspace, 2),
                            "gitRepo": protobuf.text_or_none(git, 1),
                            "gitRemote": protobuf.text_or_none(git, 2),
                            "branch": protobuf.text_or_none(workspace, 4),
                        }
                    )
                timestamps = protobuf.safe_parse(protobuf.first_bytes(fields, 2) or b"")
                entry["timestamps"] = {
                    "first": protobuf.first_int(timestamps, 1),
                    "second": protobuf.first_int(timestamps, 2),
                }
                entry["trajectoryId"] = protobuf.text_or_none(fields, 3)
                entry["conversationId"] = protobuf.text_or_none(fields, 6)
                entry["projectId"] = protobuf.text_or_none(fields, 18)
                workspaces.append(entry)
            if workspaces:
                lineage["workspaceMetadata"] = workspaces
        return lineage
    finally:
        con.close()


def conversation_first_timestamp(transcript: dict[int, TranscriptRecord]) -> str | None:
    for index in sorted(transcript):
        record = transcript[index]
        if record.created_at:
            return record.created_at
    return None


def load_message_calls(root: Path, conversation_id: str) -> dict[str, dict]:
    """Read tool-call metadata from `brain/<conversation>/messages/*.json`.

    Task completion messages repeat the launching tool call, including its opaque
    thinking signature and exact arguments. The conversation's planner payload may
    have been pruned since, so this is the only surviving copy of that call state.
    """
    folder = brain_dir(root, conversation_id) / "messages"
    calls: dict[str, dict] = {}
    if not folder.is_dir():
        return calls
    for path in folder.glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        meta = (payload.get("sourceMetadata") or {}).get("tool") or {}
        call = meta.get("toolCall") or {}
        call_id = call.get("id")
        if not isinstance(call_id, str) or not call_id:
            continue
        signature = None
        encoded = call.get("thinkingSignature")
        if isinstance(encoded, str) and encoded:
            try:
                signature = base64.b64decode(encoded, validate=True)
            except ValueError:
                signature = None
        calls[call_id] = {
            "name": call.get("name"),
            "argumentsJson": call.get("argumentsJson"),
            "signature": signature,
            "stepIndex": meta.get("stepIndex"),
        }
    return calls


def apply_message_calls(steps: list[Step], message_calls: dict[str, dict]) -> dict[str, int]:
    """Attach recorded signatures to calls whose planner payload was pruned."""
    stats = {"signatures_recovered": 0, "signature_conflicts": 0, "message_calls_without_step": 0}
    by_id = {call.id: call for step in steps for call in step.calls if call.id}
    for call_id, meta in message_calls.items():
        call = by_id.get(call_id)
        if call is None:
            # The call belonged to a compacted or pruned span that is no longer part
            # of the live history. There is no correct step to attach it to.
            stats["message_calls_without_step"] += 1
            continue
        signature = meta.get("signature")
        if not signature:
            continue
        if call.signature is None:
            call.signature = signature
            stats["signatures_recovered"] += 1
        elif call.signature != signature:
            stats["signature_conflicts"] += 1
    return stats


def task_log_dir(root: Path, conversation_id: str) -> Path:
    return brain_dir(root, conversation_id) / "tasks"
