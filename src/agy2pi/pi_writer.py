"""Write a Pi v3 session (JSONL tree) from normalized Antigravity steps.

Entry ids are deterministic (a counter) so repeated conversions are byte-stable.
A two-phase build lets compaction entries reference the entry that starts the turn
they interrupted without guessing.

The file is merge-only: a conversion appends the steps Antigravity recorded since the
last import and never rewrites what is already there, so entries Pi appended while the
user continued the session survive. What is already imported is recomputed from the
source and compared with the file, so no sidecar or provenance entries are needed.
"""

import base64
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .edit_diff import build_edit_diff, render_file_edits, start_line_from_result
from .images import IMAGE_MODES, resolve_image
from .map_tools import DEFAULT_SHELL_TOOL, SHELL_TOOLS, map_call, split_model
from .model import Call, Conversation, Counters, Step

PROVIDER = "antigravity"
API = "antigravity-api"
DEFAULT_MAX_IMAGE_BYTES = 4 * 1024 * 1024


class SessionWriteConflict(RuntimeError):
    """The existing file cannot be merged without guessing which entries are ours."""


def iso_timestamp(raw: str | None, fallback: datetime | None = None) -> str:
    """Normalize a source timestamp into ISO 8601 with milliseconds and Z."""
    if raw:
        text = raw.strip()
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            parsed = parsed.astimezone(timezone.utc)
            return (
                f"{parsed.year:04d}-{parsed.month:02d}-{parsed.day:02d}T"
                f"{parsed.hour:02d}:{parsed.minute:02d}:{parsed.second:02d}."
                f"{parsed.microsecond // 1000:03d}Z"
            )
    moment = (fallback or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return (
        f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d}T"
        f"{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d}."
        f"{moment.microsecond // 1000:03d}Z"
    )


def epoch_ms(iso: str) -> int:
    try:
        parsed = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return int(datetime.now(timezone.utc).timestamp() * 1000)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def mangle_cwd(cwd: str) -> str:
    text = cwd.replace("\\", "/")
    text = text.lstrip("/")
    for char in "/:":
        text = text.replace(char, "-")
    return f"--{text}--"


@dataclass
class _Node:
    payload: dict[str, Any]
    kind: str
    entry_id: str = ""
    parent_id: str | None = None
    step: Step | None = None


@dataclass
class WriteResult:
    path: Path
    entries: list[dict[str, Any]]
    counters: Counters = field(default_factory=Counters)
    written: dict[str, int] = field(default_factory=dict)
    skipped_images: list[dict[str, Any]] = field(default_factory=list)
    state: str = "created"
    appended_from: int = 0


class PiSessionWriter:
    def __init__(
        self,
        conversation: Conversation,
        *,
        rename_tools: bool = True,
        max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
        image_mode: str = "inline",
        shell_tool: str | None = None,
        parent_session: str | None = None,
    ) -> None:
        if image_mode not in IMAGE_MODES:
            raise ValueError(f"image mode must be one of {IMAGE_MODES}")
        shell_tool = shell_tool or DEFAULT_SHELL_TOOL
        if shell_tool not in SHELL_TOOLS:
            raise ValueError(f"shell tool must be one of {SHELL_TOOLS}")
        self.conversation = conversation
        self.rename_tools = rename_tools
        self.shell_tool = shell_tool
        self.max_image_bytes = max_image_bytes
        self.image_mode = image_mode
        self.parent_session = parent_session
        self.counters = Counters()
        self.nodes: list[_Node] = []
        self.skipped_images: list[dict[str, Any]] = []
        self._call_by_id: dict[str, Call] = {}
        self._last_iso = conversation_stamp(conversation)
        self._current_model: tuple[str, str] | None = None
        self._written: dict[str, int] = {}
        self.step_tags: list[int | None] = []

    def _stamp(self, step: Step | None) -> str:
        if step is not None and step.created_at:
            self._last_iso = iso_timestamp(step.created_at)
        return self._last_iso

    def _count(self, key: str, amount: int = 1) -> None:
        self._written[key] = self._written.get(key, 0) + amount

    def _images(self, step: Step, stamp: str, push) -> list[dict[str, Any]]:
        """Resolve a step's media according to the image policy. Returns inline blocks."""
        if not step.images:
            return []
        inline: list[dict[str, Any]] = []
        for image in step.images:
            decision = resolve_image(image.path, image.mime_type, self.image_mode, self.max_image_bytes)
            inline.extend(decision.inline_blocks)
            for item in decision.skipped:
                self.counters.drop(f"image skipped ({item.get('reason')})")
                self.skipped_images.append(item)
            for block in decision.inline_blocks:
                self._count("images")
        return inline

    def _tool_call_block(self, call: Call) -> dict[str, Any]:
        mapped = map_call(call, self.rename_tools, self.shell_tool)
        for note in mapped.notes:
            self.counters.note(f"tool map (step {call.id}): {note}")
        block: dict[str, Any] = {
            "type": "toolCall",
            "id": call.id or f"agy_{len(self.nodes)}",
            "name": mapped.name,
            "arguments": mapped.arguments,
        }
        if call.signature:
            block["thoughtSignature"] = base64.b64encode(call.signature).decode("ascii")
            self._count("signatures")
            self._count("signature_bytes", len(call.signature))
        if call.synthetic:
            self.counters.drop("note: synthetic call created for orphan tool result")
        if mapped.name != call.name:
            self._count("renamed_calls")
        return block

    def build(self) -> list[dict[str, Any]]:
        conversation = self.conversation
        self.nodes = []
        self.step_tags = []
        self._call_by_id = {
            call.id: call
            for step in conversation.steps
            for call in step.calls
            if call.id
        }
        created = conversation_stamp(conversation)
        header = {
            "type": "session",
            "version": 3,
            "id": conversation.id,
            "timestamp": created,
            "cwd": conversation.cwd,
        }
        if self.parent_session:
            header["parentSession"] = self.parent_session
        def push(payload: dict[str, Any], kind: str, step: Step | None = None) -> _Node:
            node = _Node(payload=payload, kind=kind, step=step)
            self.nodes.append(node)
            return node

        if conversation.title:
            push(
                {"type": "session_info", "name": conversation.title, "timestamp": created},
                "session_info",
            )

        for step in conversation.steps:
            self._emit_step(step, push)

        # Assign ids and parents. Ids encode the source step (`<step:06x><slot:02x>`) so an
        # entry in the file identifies the step that produced it without any bookmark, and
        # metadata entries (`ffff...`) never shift a content entry's id.
        parent: str | None = None
        meta_slot = 0
        per_step: dict[int, int] = {}
        for node in self.nodes:
            if node.step is None:
                meta_slot += 1
                node.entry_id = f"ffff{meta_slot:04x}"
            else:
                slot = per_step.get(node.step.idx, 0)
                per_step[node.step.idx] = slot + 1
                node.entry_id = f"{node.step.idx:06x}{slot:02x}"
            node.parent_id = parent
            parent = node.entry_id

        for index, node in enumerate(self.nodes):
            if node.payload.get("type") != "compaction":
                continue
            anchor = node.payload.pop("_anchorKind", None)
            turn_start = None
            for previous in reversed(self.nodes[:index]):
                if previous.kind in ("user", "custom_message"):
                    turn_start = previous.entry_id
                    break
            next_entry = self.nodes[index + 1].entry_id if index + 1 < len(self.nodes) else None
            if anchor == "turn" and turn_start:
                node.payload["firstKeptEntryId"] = turn_start
                node.payload["_anchor"] = "turn-start"
            elif next_entry:
                node.payload["firstKeptEntryId"] = next_entry
                node.payload["_anchor"] = "next-entry"
            else:
                node.payload["firstKeptEntryId"] = node.entry_id
                node.payload["_anchor"] = "retain-none"

        out: list[dict[str, Any]] = [header]
        self.step_tags = [None]
        for node in self.nodes:
            payload = dict(node.payload)
            payload.pop("_anchor", None)
            payload.setdefault("id", node.entry_id)
            payload.setdefault("parentId", node.parent_id)
            out.append({k: payload[k] for k in ("type", "id", "parentId", *payload.keys()) if k in payload})
            self.step_tags.append(node.step.idx if node.step is not None else None)
        return out

    def _tool_result_name(self, step: Step) -> str:
        """A tool result must use the same (mapped) name as its tool call.

        Pi's Google adapter sends `functionResponse.name = toolName`. Google rejects the
        whole request when that name has no matching `functionCall` (for example a
        result named `run_command` next to a call renamed to `bash`).
        """
        call = self._call_by_id.get(step.result_call_id or "")
        if call is not None:
            return map_call(call, self.rename_tools, self.shell_tool).name
        return step.result_call_name or "unknown_tool"

    def _edit_details(self, step: Step) -> dict[str, Any] | None:
        """Build Pi edit details from agy's FileEdit line list or the call arguments."""
        call = self._call_by_id.get(step.result_call_id or "")
        if call is None:
            return None
        mapped = map_call(call, True, self.shell_tool)
        if mapped.name != "edit":
            return None
        path = mapped.arguments.get("path")
        edits = mapped.arguments.get("edits")
        if step.file_edits:
            diff, patch, first = render_file_edits(step.file_edits)
            if diff:
                return {
                    "diff": diff,
                    "patch": patch,
                    "firstChangedLine": first,
                    "source": "fileEdit",
                    "path": path or step.file_edits[0].get("path"),
                }
        if isinstance(edits, list) and edits:
            start = start_line_from_result(step.text, len(edits))
            diff, patch, first = build_edit_diff(edits, path or "", start)
            if diff:
                return {
                    "diff": diff,
                    "patch": patch,
                    "firstChangedLine": first,
                    "source": "arguments",
                    "path": path,
                }
        return None

    def _emit_step(self, step: Step, push) -> None:
        stamp = self._stamp(step)
        if step.kind == "user":
            text = step.text or ""
            blocks = self._images(step, stamp, push)
            if text.strip() or blocks:
                content: Any = text if not blocks else ([{"type": "text", "text": text}] + blocks)
                push(
                    {
                        "type": "message",
                        "timestamp": stamp,
                        "message": {
                            "role": "user",
                            "content": content,
                            "timestamp": epoch_ms(stamp),
                        },
                    },
                    "user",
                    step,
                )
                self._count("user_messages")
            else:
                self.counters.drop("empty user step")
        elif step.kind == "planner":
            self._emit_assistant(step, stamp, push)
        elif step.kind == "tool_result":
            blocks: list[dict[str, Any]] = []
            text = step.text or ""
            if text:
                blocks.append({"type": "text", "text": text})
            blocks.extend(self._images(step, stamp, push))
            if not blocks:
                blocks.append({"type": "text", "text": "(no output)"})
                self.counters.drop("empty tool result replaced with placeholder")
            details: dict[str, Any] = {}
            edit_details = self._edit_details(step)
            if edit_details is not None:
                details["diff"] = edit_details["diff"]
                details["patch"] = edit_details["patch"]
                if edit_details.get("firstChangedLine") is not None:
                    details["firstChangedLine"] = edit_details["firstChangedLine"]
                self._count("edit_diffs")
                self._count(f"edit_diffs_{edit_details['source']}")
            if step.output_path:
                # Pi's bash tool calls this `fullOutputPath`. The text it writes already
                # points at the file, and Antigravity's text does too.
                details["fullOutputPath"] = step.output_path
            push(
                {
                    "type": "message",
                    "timestamp": stamp,
                    "message": {
                        "role": "toolResult",
                        "toolCallId": step.result_call_id or f"agy_result_{step.idx}",
                        "toolName": self._tool_result_name(step),
                        "content": blocks,
                        "isError": bool(step.is_error),
                        **({"details": details} if details else {}),
                        "timestamp": epoch_ms(stamp),
                    },
                },
                "tool_result",
                step,
            )
            self._count("tool_results")
            if step.output_path:
                self._count("tool_output_refs")
                self._count("tool_output_bytes", step.output_bytes or 0)
        elif step.kind == "system":
            text = step.text or ""
            if not text.strip():
                self.counters.drop("empty system message")
                return
            push(
                {
                    "type": "custom_message",
                    "customType": "antigravity.notice",
                    "content": text,
                    "display": False,
                    "timestamp": stamp,
                },
                "custom_message",
                step,
            )
            self._count("system_messages")
        elif step.kind == "notice":
            # Quota/limit toasts are UI, not model context. Antigravity never sent them.
            self.counters.drop("quota notice not migrated")
        elif step.kind == "checkpoint":
            self._emit_checkpoint(step, stamp, push)
        else:
            self.counters.drop(f"unknown step type {step.raw_type} not migrated")

    def _emit_assistant(self, step: Step, stamp: str, push) -> None:
        content: list[dict[str, Any]] = []
        if step.thinking and step.thinking.strip():
            content.append({"type": "thinking", "thinking": step.thinking})
            self._count("thinking_blocks")
        if step.text and step.text.strip():
            content.append({"type": "text", "text": step.text})
            self._count("assistant_text_blocks")
        for call in step.calls:
            content.append(self._tool_call_block(call))
            self._count("tool_calls")
        if not content:
            self.counters.drop("empty assistant step")
            return

        runtime_model, level = split_model(step.model)
        if runtime_model:
            key = (runtime_model, level or "")
            if self._current_model != key:
                push(
                    {"type": "model_change", "provider": PROVIDER, "modelId": runtime_model, "timestamp": stamp},
                    "model_change",
                    step,
                )
                if level:
                    push(
                        {
                            "type": "thinking_level_change",
                            "thinkingLevel": level,
                            "timestamp": stamp,
                        },
                        "thinking_level_change",
                        step,
                    )
                self._current_model = key

        stop_reason = "toolUse" if step.calls else "stop"
        if step.status == 7:
            stop_reason = "error"
        elif step.status == 6:
            stop_reason = "aborted"
        message: dict[str, Any] = {
            "role": "assistant",
            "content": content,
            "api": API,
            "provider": PROVIDER,
            "model": runtime_model or "unknown",
            "stopReason": stop_reason,
            "timestamp": epoch_ms(stamp),
        }
        if step.model:
            message["responseModel"] = step.model
        if level:
            message["thinkingLevel"] = level
        message["usage"] = (step.usage.as_pi_usage() if step.usage else {
            "input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 0,
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
        })
        if step.error_message:
            message["errorMessage"] = step.error_message
        push({"type": "message", "timestamp": stamp, "message": message}, "assistant", step)
        self._count("assistant_messages")

    def _emit_checkpoint(self, step: Step, stamp: str, push) -> None:
        if not step.summary:
            self.counters.drop("checkpoint without recoverable summary")
            return
        tokens_before = step.tokens_before
        if tokens_before is None:
            tokens_before = 0
            self.counters.drop("checkpoint tokensBefore estimated as 0 (no recorded usage)")
        payload: dict[str, Any] = {
            "type": "compaction",
            "summary": step.summary,
            "tokensBefore": int(tokens_before),
            "fromHook": True,
            "timestamp": stamp,
            "_anchorKind": "turn",
        }
        if step.usage is not None:
            payload["usage"] = step.usage.as_pi_usage()
        push(payload, "compaction", step)
        self._count("compactions")


def conversation_stamp(conversation: Conversation) -> str:
    """Stable ISO stamp for a conversation, independent of when conversion runs."""
    return iso_timestamp(conversation.created_at, datetime(1970, 1, 1, tzinfo=timezone.utc))


def session_file_path(base_dir: Path, conversation: Conversation) -> Path:
    folder = base_dir / mangle_cwd(conversation.cwd)
    stamp = conversation_stamp(conversation).replace(":", "-").replace(".", "-")
    return folder / f"{stamp}_{conversation.id}.jsonl"


def serialize_entries(entries: list[dict[str, Any]]) -> bytes:
    return "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries).encode("utf-8")


def _decode_lines(data: bytes) -> list[dict[str, Any]] | None:
    entries: list[dict[str, Any]] = []
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            return None
    return entries


def _free_id(used: set[str], candidate: str | None) -> str:
    text = candidate or "ffffffff"
    if text not in used:
        return text
    try:
        value = int(text, 16)
    except ValueError:
        value = 1
    while True:
        value = (value + 1) & 0xFFFFFFFF
        text = f"{value:08x}"
        if text not in used:
            return text


def _remap_refs(entry: dict[str, Any], mapping: dict[str, str]) -> None:
    for key in ("firstKeptEntryId", "targetId", "fromId"):
        ref = entry.get(key)
        if isinstance(ref, str) and ref in mapping:
            entry[key] = mapping[ref]


# Metadata entries Pi appends on its own (a rename, a bookmark). They never participate in
# the prefix comparison, so `/name` or `/label` does not look like a different import.
_METADATA_TYPES = {"session_info", "label"}

# Entries that mean the conversation was continued. A rename or a bookmark does not.
_CONTINUATION_TYPES = {"message", "compaction", "branch_summary", "custom_message"}


def _content_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [entry for entry in entries if entry.get("type") not in _METADATA_TYPES]


def merge_session_file(
    path: Path, entries: list[dict[str, Any]], tags: list[int | None]
) -> tuple[str, int, int]:
    """Append the steps Antigravity gained since the last import, never rewriting the file.

    The imported part is recomputed from the source and compared with the file entry by
    entry. Ids carry the source step, so an entry that is present identifies the step that
    produced it without a bookmark.

    Returns `(state, bytes_appended, first_new_step)`, with state one of `created`,
    `unchanged`, `appended` (a linear continuation) or `branched` (Pi had continued the
    session, so the new steps become a sibling branch and a label keeps Pi's line current).
    """
    data = serialize_entries(entries)
    if not path.exists() or not path.read_bytes().strip():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".jsonl.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        return "created", len(data), 0

    existing_bytes = path.read_bytes()
    existing = _decode_lines(existing_bytes)
    if existing is None:
        raise SessionWriteConflict(f"{path.name}: not a valid Pi session file. Left untouched")

    fresh = _content_entries(entries)
    current = _content_entries(existing)
    if not fresh or not current or fresh[0] != current[0]:
        raise SessionWriteConflict(
            f"{path.name}: the existing session does not start with this conversation's header. Left untouched"
        )

    matched = 0
    while matched < min(len(fresh), len(current)) and fresh[matched] == current[matched]:
        matched += 1

    # A file entry that uses an id this build would generate is an older import of the same
    # step, not something Pi wrote. Merging it would duplicate content, so leave it alone.
    entry_ids = {entry.get("id") for entry in entries if entry.get("id")}
    if matched < len(current) and current[matched].get("id") in entry_ids:
        raise SessionWriteConflict(
            f"{path.name}: the imported part of the session is not what this build would write "
            "(a converter upgrade or an in-place edit), so it was left untouched"
        )

    by_id = {entry.get("id"): entry for entry in existing}
    tip = -1
    for index in range(len(entries) - 1, -1, -1):
        entry = entries[index]
        if entry.get("type") in _METADATA_TYPES:
            continue
        if by_id.get(entry.get("id")) == entry:
            tip = index
            break
    if tip < 0:
        raise SessionWriteConflict(
            f"{path.name}: none of the regenerated entries is present in the session. Left untouched"
        )
    if tip == len(entries) - 1:
        return "unchanged", 0, 0

    segment = entries[tip + 1 :]
    used = {entry.get("id") for entry in existing if entry.get("id")}
    mapping: dict[str, str] = {}
    appended: list[dict[str, Any]] = []
    parent = entries[tip].get("id")
    for entry in segment:
        new_id = _free_id(used, entry.get("id"))
        used.add(new_id)
        mapping[entry["id"]] = new_id
        copy = dict(entry)
        copy["id"] = new_id
        copy["parentId"] = parent
        parent = new_id
        appended.append(copy)
    for entry in appended:
        _remap_refs(entry, mapping)
        anchor = entry.get("firstKeptEntryId")
        if isinstance(anchor, str) and anchor not in used:
            entry["firstKeptEntryId"] = entries[tip].get("id") or entry["id"]

    continued = any(
        entry.get("id") not in entry_ids and entry.get("type") in _CONTINUATION_TYPES
        for entry in existing
    )
    payload = serialize_entries(appended)
    if continued:
        # Keep Pi's own line current: the label is the last entry and hangs off the previous
        # leaf, so Pi continues from its own branch while /tree shows the imported one.
        label = {
            "type": "label",
            "id": _free_id(used, "ffffffff"),
            "parentId": existing[-1].get("id"),
            "targetId": appended[-1]["id"],
            "label": "antigravity import",
            "timestamp": appended[-1].get("timestamp") or appended[0].get("timestamp") or "",
        }
        payload += serialize_entries([label])
    with path.open("ab") as handle:
        handle.write(payload)
    first_step = next(
        (tags[index] for index in range(tip + 1, len(tags)) if tags[index] is not None), 0
    )
    return ("branched" if continued else "appended"), len(payload), int(first_step)


def write_session(
    conversation: Conversation,
    base_dir: Path,
    *,
    rename_tools: bool = True,
    max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
    image_mode: str = "inline",
    shell_tool: str | None = None,
    parent_session: str | None = None,
) -> WriteResult:
    """Merge one conversation into its Pi session. `state` is created/unchanged/appended/branched."""
    writer = PiSessionWriter(
        conversation,
        rename_tools=rename_tools,
        max_image_bytes=max_image_bytes,
        image_mode=image_mode,
        shell_tool=shell_tool,
        parent_session=parent_session,
    )
    entries = writer.build()
    tags = list(writer.step_tags)
    path = session_file_path(base_dir, conversation)
    state, _appended, first_step = merge_session_file(path, entries, tags)
    return WriteResult(
        path=path,
        entries=entries,
        counters=writer.counters,
        written=dict(writer._written),
        skipped_images=list(writer.skipped_images),
        state=state,
        appended_from=first_step if state in ("appended", "branched") else 0,
    )
