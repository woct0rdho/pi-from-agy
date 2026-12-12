"""Validation: source-vs-session audit, plus a Pi-side load check through Pi's own loader."""

import base64
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .model import Conversation

NODE_SCRIPT = Path(__file__).with_name("pi_verify.mjs")
PI_MODULE_CANDIDATES = (
    r"C:\pi-antigravity\node_modules\@earendil-works\pi-coding-agent\dist\core",
    str(Path.home() / "AppData/Local/pnpm/store"),
)


def find_session_manager_module() -> str | None:
    """Locate `session-manager.js` of an installed Pi coding agent."""
    env = os.environ.get("PI_SESSION_MANAGER")
    if env and Path(env).exists():
        return env
    candidates: list[Path] = [Path(PI_MODULE_CANDIDATES[0])]
    # pnpm store layout: <store>/v11/links/@earendil-works/pi-coding-agent/<ver>/<hash>/node_modules/...
    store = Path.home() / "AppData/Local/pnpm/store"
    if store.is_dir():
        for version_dir in sorted(store.glob("v*/links/@earendil-works/pi-coding-agent/*"), reverse=True):
            for candidate in version_dir.glob("*/node_modules/@earendil-works/pi-coding-agent/dist/core"):
                candidates.append(candidate)
    for candidate in candidates:
        if (candidate / "session-manager.js").exists():
            return str(candidate)
    return None


@dataclass
class Audit:
    ok: bool
    problems: list[str] = field(default_factory=list)
    source: dict = field(default_factory=dict)
    session: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"ok": self.ok, "problems": self.problems, "source": self.source, "session": self.session}


def source_inventory(conversation: Conversation) -> dict:
    thinking_chars = sum(len(step.thinking or "") for step in conversation.steps)
    signatures = [
        call.signature
        for step in conversation.steps
        for call in step.calls
        if call.signature
    ]
    convertible_assistants = sum(
        1
        for step in conversation.steps
        if step.kind == "planner"
        and ((step.text or "").strip() or (step.thinking or "").strip() or step.calls)
    )
    return {
        "steps": len(conversation.steps),
        "user_steps": sum(1 for s in conversation.steps if s.kind == "user"),
        "planner_steps": sum(1 for s in conversation.steps if s.kind == "planner"),
        "planner_steps_with_content": convertible_assistants,
        "tool_result_steps": sum(1 for s in conversation.steps if s.kind == "tool_result"),
        "system_steps": sum(1 for s in conversation.steps if s.kind == "system"),
        "notice_steps": sum(1 for s in conversation.steps if s.kind == "notice"),
        "checkpoint_steps": sum(1 for s in conversation.steps if s.kind == "checkpoint"),
        "unknown_steps": sum(1 for s in conversation.steps if s.kind == "unknown"),
        "thinking_blocks": sum(1 for s in conversation.steps if (s.thinking or "").strip()),
        "thinking_chars": thinking_chars,
        "tool_calls": sum(len(s.calls) for s in conversation.steps),
        "signatures": len(signatures),
        "signature_bytes": sum(len(sig) for sig in signatures),
        "summaries": sum(1 for s in conversation.steps if s.summary),
        "summary_chars": sum(len(s.summary or "") for s in conversation.steps),
        "images": sum(len(s.images) for s in conversation.steps),
        "models": sorted({s.model for s in conversation.steps if s.model}),
    }


def session_inventory(session_path: Path) -> dict:
    """Count what actually landed in the Pi JSONL, independently of the writer."""
    counts = {
        "lines": 0,
        "user_messages": 0,
        "assistant_messages": 0,
        "tool_calls": 0,
        "tool_calls_with_signature": 0,
        "signature_bytes": 0,
        "thinking_blocks": 0,
        "thinking_chars": 0,
        "text_blocks": 0,
        "tool_results": 0,
        "custom_messages": 0,
        "compactions": 0,
        "summary_chars": 0,
        "images": 0,
        "images_referenced": 0,
        "unpaired_results": 0,
    }
    call_ids: set[str] = set()
    for raw in session_path.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        counts["lines"] += 1
        entry = json.loads(raw)
        etype = entry.get("type")
        if etype == "compaction":
            counts["compactions"] += 1
            counts["summary_chars"] += len(entry.get("summary") or "")
        elif etype == "custom_message":
            counts["custom_messages"] += 1
        elif etype == "custom" and entry.get("customType") == "agy.image":
            images = (entry.get("data") or {}).get("images") or []
            counts["images_referenced"] += len(images)
        elif etype == "message":
            message = entry.get("message") or {}
            role = message.get("role")
            if role == "user":
                counts["user_messages"] += 1
                content = message.get("content")
                if isinstance(content, list):
                    counts["images"] += sum(1 for block in content if block.get("type") == "image")
            elif role == "assistant":
                counts["assistant_messages"] += 1
                for block in message.get("content") or []:
                    if block.get("type") == "thinking":
                        counts["thinking_blocks"] += 1
                        counts["thinking_chars"] += len(block.get("thinking") or "")
                    elif block.get("type") == "text":
                        counts["text_blocks"] += 1
                    elif block.get("type") == "toolCall":
                        counts["tool_calls"] += 1
                        call_ids.add(block.get("id"))
                        signature = block.get("thoughtSignature")
                        if signature:
                            counts["tool_calls_with_signature"] += 1
                            counts["signature_bytes"] += len(base64.b64decode(signature))
            elif role == "toolResult":
                counts["tool_results"] += 1
                if message.get("toolCallId") not in call_ids:
                    counts["unpaired_results"] += 1
                for block in message.get("content") or []:
                    if block.get("type") == "image":
                        counts["images"] += 1
    return counts


def audit(
    conversation: Conversation,
    session_path: Path,
    writer_counts: dict | None = None,
    skipped_images: list[dict] | None = None,
    expect_images: int | None = None,
) -> Audit:
    problems: list[str] = []
    source = source_inventory(conversation)
    session = session_inventory(session_path)
    skipped_images = skipped_images or []
    skipped_by_path = {item.get("path") for item in skipped_images}
    if expect_images is None:
        expect_images = source["images"] - len(
            [img for step in conversation.steps for img in step.images if img.path in skipped_by_path]
        )
    source["images_skipped"] = len(skipped_images)
    source["images_convertible"] = expect_images

    expected = {
        "user_messages": source["user_steps"],
        "assistant_messages": source["planner_steps_with_content"],
        "tool_calls": source["tool_calls"],
        "tool_calls_with_signature": source["signatures"],
        "signature_bytes": source["signature_bytes"],
        "thinking_blocks": source["thinking_blocks"],
        "thinking_chars": source["thinking_chars"],
        "tool_results": source["tool_result_steps"],
        "compactions": source["summaries"],
        "summary_chars": source["summary_chars"],
        "images": expect_images,
    }
    for key, value in expected.items():
        actual = session.get(key, 0)
        if actual != value:
            problems.append(f"{key}: source={value} session={actual}")
    if session["unpaired_results"]:
        problems.append(f"unpaired tool results: {session['unpaired_results']}")
    if writer_counts is not None and writer_counts.get("thinking_blocks") != source["thinking_blocks"]:
        problems.append("writer thinking block count disagrees with source")
    if session["images_referenced"] > source["images"]:
        problems.append(
            f"more referenced images ({session['images_referenced']}) than the source carries ({source['images']})"
        )
    return Audit(ok=not problems, problems=problems, source=source, session=session)


@dataclass
class PiLoad:
    ok: bool
    error: str | None = None
    report: dict | None = None


def pi_load(session_path: Path, module_dir: str | None = None, write_test: bool = False) -> PiLoad:
    module = module_dir or find_session_manager_module()
    if module is None:
        return PiLoad(ok=False, error="Pi SessionManager module not found")
    node = shutil.which("node")
    if node is None:
        return PiLoad(ok=False, error="node executable not found")
    command = [node, str(NODE_SCRIPT), str(session_path), module]
    if write_test:
        command.append("--write-test")
    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    if completed.returncode != 0:
        return PiLoad(ok=False, error=(completed.stderr or completed.stdout or "unknown error").strip())
    try:
        return PiLoad(ok=True, report=json.loads(completed.stdout))
    except json.JSONDecodeError as exc:
        return PiLoad(ok=False, error=f"unparsable verifier output: {exc}")


def compare_with_pi(audit_result: Audit, report: dict) -> list[str]:
    """Cross-check our JSONL reading against Pi's own loader."""
    problems: list[str] = []
    session = audit_result.session
    if report.get("jsonErrors"):
        problems.append(f"Pi line parse errors: {report['jsonErrors']}")
    if report.get("thinkingBlocks") != session["thinking_blocks"]:
        problems.append(
            f"Pi thinking blocks {report.get('thinkingBlocks')} != jsonl {session['thinking_blocks']}"
        )
    if report.get("toolCalls") != session["tool_calls"]:
        problems.append(f"Pi tool calls {report.get('toolCalls')} != jsonl {session['tool_calls']}")
    if report.get("toolCallsWithSignature") != session["tool_calls_with_signature"]:
        problems.append(
            "Pi signed tool calls "
            f"{report.get('toolCallsWithSignature')} != jsonl {session['tool_calls_with_signature']}"
        )
    if report.get("toolCallSignatureBytes") != session["signature_bytes"]:
        problems.append(
            "Pi signature bytes "
            f"{report.get('toolCallSignatureBytes')} != jsonl {session['signature_bytes']}"
        )
    if report.get("unpairedResults"):
        problems.append(f"Pi reports {report['unpairedResults']} unpaired tool results")
    for compaction in report.get("compactions") or []:
        if not compaction.get("firstKeptResolves"):
            problems.append(f"compaction {compaction.get('id')} points at a missing firstKeptEntryId")
        if compaction.get("summaryStartsWithSummaryTag"):
            problems.append(f"compaction {compaction.get('id')} summary kept the <summary> wrapper")
    if not report.get("contextMessages"):
        problems.append("Pi built an empty context")
    return problems
