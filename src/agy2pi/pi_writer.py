"""Write a Pi v3 session (JSONL tree) from normalized Antigravity steps.

Entry ids are deterministic (a counter) so repeated conversions are byte-stable.
A two-phase build lets compaction entries reference the entry that starts the turn
they interrupted without guessing.
"""

import base64
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .edit_diff import build_edit_diff, render_file_edits, start_line_from_result
from .images import IMAGE_MODES, reference_entry, resolve_image
from .map_tools import DEFAULT_SHELL_TOOL, SHELL_TOOLS, map_call, split_model
from .model import Call, Conversation, Counters, Step

PROVIDER = "antigravity"
API = "antigravity-api"
DEFAULT_MAX_IMAGE_BYTES = 4 * 1024 * 1024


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


class PiSessionWriter:
    def __init__(
        self,
        conversation: Conversation,
        *,
        rename_tools: bool = True,
        max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
        image_mode: str = "reference",
        include_subagent_note: str | None = None,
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
        self.include_subagent_note = include_subagent_note
        self.parent_session = parent_session
        self.counters = Counters()
        self.nodes: list[_Node] = []
        self.skipped_images: list[dict[str, Any]] = []
        self._next_id = 1
        self._call_by_id: dict[str, Call] = {}
        self._last_iso = iso_timestamp(conversation.created_at)
        self._current_model: tuple[str, str] | None = None
        self._written: dict[str, int] = {}

    def _new_id(self) -> str:
        entry_id = f"{self._next_id:08x}"
        self._next_id += 1
        return entry_id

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
        references: list[dict[str, Any]] = []
        for image in step.images:
            decision = resolve_image(image.path, image.mime_type, self.image_mode, self.max_image_bytes)
            inline.extend(decision.inline_blocks)
            references.extend(decision.references)
            for item in decision.skipped:
                self.counters.drop(f"image skipped ({item.get('reason')})")
                self.skipped_images.append(item)
            for block in decision.inline_blocks:
                self._count("images")
        if references:
            self._count("images_referenced", len(references))
            push(reference_entry(step.idx, stamp, references), "custom", step)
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
        self._call_by_id = {
            call.id: call
            for step in conversation.steps
            for call in step.calls
            if call.id
        }
        created = iso_timestamp(conversation.created_at)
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
        push(
            {
                "type": "custom",
                "customType": "agy.migration",
                "data": {
                    "conversationId": conversation.id,
                    "title": conversation.title,
                    "source": "antigravity-cli",
                    "model": next((step.model for step in conversation.steps if step.model), None),
                    "toolRename": self.rename_tools,
                    "cwdOriginal": conversation.cwd_original,
                    "updatedAt": conversation.updated_at,
                    "subagents": self.include_subagent_note,
                    "lineage": conversation.provenance,
                },
                "timestamp": created,
            },
            "custom",
        )

        for step in conversation.steps:
            self._emit_step(step, push)

        # Assign ids/parents, then resolve compaction anchors.
        parent: str | None = None
        for node in self.nodes:
            node.entry_id = self._new_id()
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
        for node in self.nodes:
            payload = dict(node.payload)
            anchor = payload.pop("_anchor", None)
            if anchor and payload.get("type") == "compaction":
                payload.setdefault("details", {})
                payload["details"].setdefault("agy", {})["firstKeptSource"] = anchor
            payload.setdefault("id", node.entry_id)
            payload.setdefault("parentId", node.parent_id)
            out.append({k: payload[k] for k in ("type", "id", "parentId", *payload.keys()) if k in payload})
        return out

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
        for position, error in enumerate(step.transcript_errors):
            push(
                {
                    "type": "custom",
                    "customType": "agy.transcriptError",
                    "data": {
                        "step": step.idx,
                        "kind": step.kind,
                        "stepType": step.raw_type,
                        "status": step.status,
                        "position": position,
                        "error": error,
                    },
                    "timestamp": stamp,
                },
                "custom",
                step,
            )
            self._count("transcript_errors")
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
            agy_details: dict[str, Any] = {}
            edit_details = self._edit_details(step)
            if edit_details is not None:
                details["diff"] = edit_details["diff"]
                details["patch"] = edit_details["patch"]
                if edit_details.get("firstChangedLine") is not None:
                    details["firstChangedLine"] = edit_details["firstChangedLine"]
                agy_details["editDiffSource"] = edit_details["source"]
                agy_details["editPath"] = edit_details.get("path")
                self._count("edit_diffs")
                self._count(f"edit_diffs_{edit_details['source']}")
            if step.output_path:
                agy_details["outputPath"] = step.output_path
                agy_details["outputBytes"] = step.output_bytes
            if agy_details:
                details["agy"] = agy_details
            push(
                {
                    "type": "message",
                    "timestamp": stamp,
                    "message": {
                        "role": "toolResult",
                        "toolCallId": step.result_call_id or f"agy_result_{step.idx}",
                        "toolName": step.result_call_name or "unknown_tool",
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
                    "customType": "antigravity.system",
                    "content": text,
                    "display": False,
                    "timestamp": stamp,
                },
                "custom_message",
                step,
            )
            self._count("system_messages")
        elif step.kind == "notice":
            push(
                {
                    "type": "custom",
                    "customType": "agy.notice",
                    "data": {
                        "step": step.idx,
                        "status": step.status,
                        "text": step.text,
                        "detail": step.notice_detail,
                        "code": step.notice_code,
                    },
                    "timestamp": stamp,
                },
                "custom",
                step,
            )
            self.counters.drop("notice kept as provenance entry only")
        elif step.kind == "checkpoint":
            self._emit_checkpoint(step, stamp, push)
        else:
            push(
                {
                    "type": "custom",
                    "customType": "agy.unknown",
                    "data": {"step": step.idx, "stepType": step.raw_type, "status": step.status, "text": step.text},
                    "timestamp": stamp,
                },
                "custom",
                step,
            )
            self.counters.drop("unknown step type kept as provenance entry only")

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
        if step.wrapper:
            push(
                {
                    "type": "custom",
                    "customType": "agy.checkpoint",
                    "data": {
                        "step": step.idx,
                        "summarySource": step.summary_source,
                        "wrapper": step.wrapper,
                    },
                    "timestamp": stamp,
                },
                "custom",
                step,
            )
        if not step.summary:
            self.counters.drop("checkpoint without recoverable summary")
            return
        tokens_before = step.tokens_before
        if tokens_before is None:
            tokens_before = 0
            self.counters.drop("checkpoint tokensBefore estimated as 0 (no recorded usage)")
        details: dict[str, Any] = {
            "agy": {
                "checkpointStep": step.idx,
                "summarySource": step.summary_source,
                "tokensBeforeSource": step.tokens_before_source or "none",
            }
        }
        if step.artifacts:
            details["agy"]["artifacts"] = step.artifacts
        payload: dict[str, Any] = {
            "type": "compaction",
            "summary": step.summary,
            "tokensBefore": int(tokens_before),
            "fromHook": True,
            "details": details,
            "timestamp": stamp,
            "_anchorKind": "turn",
        }
        if step.usage is not None:
            payload["usage"] = step.usage.as_pi_usage()
        push(payload, "compaction", step)
        self._count("compactions")


def session_file_path(base_dir: Path, conversation: Conversation) -> Path:
    folder = base_dir / mangle_cwd(conversation.cwd)
    stamp = iso_timestamp(conversation.created_at).replace(":", "-").replace(".", "-")
    return folder / f"{stamp}_{conversation.id}.jsonl"


def write_session(
    conversation: Conversation,
    base_dir: Path,
    *,
    rename_tools: bool = True,
    max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
    image_mode: str = "reference",
    overwrite: bool = False,
    subagent_note: str | None = None,
    shell_tool: str | None = None,
    parent_session: str | None = None,
) -> WriteResult:
    writer = PiSessionWriter(
        conversation,
        rename_tools=rename_tools,
        max_image_bytes=max_image_bytes,
        image_mode=image_mode,
        include_subagent_note=subagent_note,
        shell_tool=shell_tool,
        parent_session=parent_session,
    )
    entries = writer.build()
    path = session_file_path(base_dir, conversation)
    if path.exists() and not overwrite:
        raise FileExistsError(f"refusing to overwrite existing session: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".jsonl.tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as handle:
        for entry in entries:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    os.replace(tmp, path)
    return WriteResult(
        path=path,
        entries=entries,
        counters=writer.counters,
        written=dict(writer._written),
        skipped_images=list(writer.skipped_images),
    )
