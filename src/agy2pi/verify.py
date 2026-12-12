"""Validation: source-vs-session audit, plus a Pi-side load check through Pi's own loader."""

import base64
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .edit_diff import edits_have_change
from .map_tools import map_call
from .model import Conversation

NODE_SCRIPT = Path(__file__).with_name("pi_verify.mjs")
PI_PACKAGE = "@earendil-works/pi-coding-agent"
SESSION_MANAGER_NAME = "session-manager.js"


def _module_dir_from(path: Path) -> Path | None:
    """Accept a dist/core dir, a session-manager.js file, or a package root."""
    path = path.expanduser()
    if path.is_file() and path.name == SESSION_MANAGER_NAME:
        return path.parent
    if (path / SESSION_MANAGER_NAME).is_file():
        return path
    candidate = path / "dist" / "core"
    if (candidate / SESSION_MANAGER_NAME).is_file():
        return candidate
    return None


def _package_version(module_dir: Path) -> tuple[int, ...]:
    package_json = module_dir.parent.parent / "package.json"
    text = ""
    try:
        text = package_json.read_text(encoding="utf-8")
        raw = json.loads(text).get("version") or ""
    except (OSError, json.JSONDecodeError):
        raw = ""
    match = re.match(r"^(\d+(?:\.\d+)*)", raw)
    if match:
        return tuple(int(part) for part in match.group(1).split("."))
    # pnpm store: .../pi-coding-agent/<version>/<hash>/node_modules/...
    for part in module_dir.parts:
        match = re.match(r"^(\d+)\.(\d+)\.(\d+)", part)
        if match:
            return tuple(int(group) for group in match.groups())
    return ()


def _candidate_module_dirs() -> list[Path]:
    candidates: list[Path] = []
    env = os.environ.get("PI_SESSION_MANAGER")
    if env:
        resolved = _module_dir_from(Path(env))
        if resolved is not None:
            candidates.append(resolved)
    if os.environ.get("PI_MODULE_DIR"):
        resolved = _module_dir_from(Path(os.environ["PI_MODULE_DIR"]))
        if resolved is not None:
            candidates.append(resolved)

    home = Path.home()
    search_roots: list[Path] = [
        Path.cwd(),
        Path(__file__).resolve().parent,
        home,
        home / ".local" / "share",
        home / ".local",
        home / "AppData" / "Local",
        home / "Library",
    ]

    # Package installed next to a project or tool checkout.
    for root in search_roots:
        for parent in (root, *root.parents) if root != home else (root,):
            node_modules = parent / "node_modules" / PI_PACKAGE / "dist" / "core"
            if node_modules.is_dir():
                candidates.append(node_modules)

    # pnpm stores (Linux, macOS, Windows).
    pnpm_stores = [
        home / ".local" / "share" / "pnpm" / "store",
        home / "Library" / "pnpm" / "store",
        home / "AppData" / "Local" / "pnpm" / "store",
        home / ".pnpm-store",
    ]
    for store in pnpm_stores:
        if not store.is_dir():
            continue
        for link in store.glob(f"v*/links/{PI_PACKAGE}/*/*/node_modules/{PI_PACKAGE}/dist/core"):
            candidates.append(link)

    # Global npm / bun / nvm installs.
    global_roots = [
        home / ".bun" / "install" / "global" / "node_modules",
        home / ".npm-global" / "lib" / "node_modules",
        home / ".local" / "lib" / "node_modules",
        Path("/usr/local/lib/node_modules"),
        Path("/usr/lib/node_modules"),
    ]
    for root in global_roots:
        candidate = root / PI_PACKAGE / "dist" / "core"
        if candidate.is_dir():
            candidates.append(candidate)
    for candidate in home.glob(f".nvm/versions/node/*/lib/node_modules/{PI_PACKAGE}/dist/core"):
        candidates.append(candidate)

    # Fall back to asking the package managers, but only when the stat-only scan
    # found nothing: these spawn a process and are not free.
    if not candidates:
        for command in (["npm", "root", "-g"], ["pnpm", "root", "-g"]):
            if shutil.which(command[0]) is None:
                continue
            try:
                completed = subprocess.run(
                    command, capture_output=True, text=True, timeout=15, encoding="utf-8"
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if completed.returncode != 0 or not completed.stdout.strip():
                continue
            root = Path(completed.stdout.strip())
            candidate = root / PI_PACKAGE / "dist" / "core"
            if candidate.is_dir():
                candidates.append(candidate)
            for link in root.glob(f"{PI_PACKAGE}/dist/core"):
                candidates.append(link)

    unique: dict[Path, None] = {}
    for candidate in candidates:
        resolved = _module_dir_from(candidate)
        if resolved is not None:
            unique[resolved.resolve()] = None
    return list(unique)


_MODULE_CACHE: dict[tuple[str | None, str | None, str], str | None] = {}


def find_session_manager_module() -> str | None:
    """Locate `session-manager.js` of an installed Pi coding agent, cross-platform."""
    key = (
        os.environ.get("PI_SESSION_MANAGER"),
        os.environ.get("PI_MODULE_DIR"),
        str(Path.home()),
    )
    if key in _MODULE_CACHE:
        return _MODULE_CACHE[key]
    candidates = _candidate_module_dirs()
    if candidates:
        best = max(candidates, key=_package_version)
        result: str | None = str(best)
    else:
        result = None
    _MODULE_CACHE[key] = result
    return result


def clear_module_cache() -> None:
    _MODULE_CACHE.clear()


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
    calls = {call.id: call for step in conversation.steps for call in step.calls if call.id}
    edit_diffs = 0
    for step in conversation.steps:
        if step.kind != "tool_result":
            continue
        call = calls.get(step.result_call_id or "")
        if call is None:
            continue
        mapped = map_call(call, True)
        edits = mapped.arguments.get("edits")
        if mapped.name == "edit" and edits_have_change(
            step.file_edits, edits if isinstance(edits, list) else None
        ):
            edit_diffs += 1
    return {
        "steps": len(conversation.steps),
        "user_steps": sum(1 for s in conversation.steps if s.kind == "user"),
        "user_steps_with_content": sum(
            1
            for s in conversation.steps
            if s.kind == "user" and ((s.text or "").strip() or s.images)
        ),
        "planner_steps": sum(1 for s in conversation.steps if s.kind == "planner"),
        "planner_steps_with_content": convertible_assistants,
        "tool_result_steps": sum(1 for s in conversation.steps if s.kind == "tool_result"),
        "edit_diffs": edit_diffs,
        "tool_output_files": sum(1 for s in conversation.steps if s.output_path),
        "tool_output_bytes": sum(s.output_bytes or 0 for s in conversation.steps if s.output_path),
        "system_steps": sum(1 for s in conversation.steps if s.kind == "system"),
        "system_steps_with_content": sum(
            1 for s in conversation.steps if s.kind == "system" and (s.text or "").strip()
        ),
        "notice_steps": sum(1 for s in conversation.steps if s.kind == "notice"),
        "checkpoint_steps": sum(1 for s in conversation.steps if s.kind == "checkpoint"),
        "unknown_steps": sum(1 for s in conversation.steps if s.kind == "unknown"),
        "transcript_errors": sum(len(s.transcript_errors) for s in conversation.steps),
        "thinking_blocks": sum(1 for s in conversation.steps if (s.thinking or "").strip()),
        "thinking_chars": thinking_chars,
        "tool_calls": sum(len(s.calls) for s in conversation.steps),
        "signatures": len(signatures),
        "signature_bytes": sum(len(sig) for sig in signatures),
        "summaries": sum(1 for s in conversation.steps if s.summary),
        "summary_chars": sum(len(s.summary or "") for s in conversation.steps),
        "checkpoint_artifacts": sum(len(s.artifacts) for s in conversation.steps),
        "checkpoint_artifact_bytes": sum(
            artifact.get("bytes") or 0 for s in conversation.steps for artifact in s.artifacts
        ),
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
        "edit_diffs": 0,
        "custom_messages": 0,
        "notices": 0,
        "transcript_errors": 0,
        "compactions": 0,
        "summary_chars": 0,
        "checkpoint_artifacts": 0,
        "checkpoint_artifact_bytes": 0,
        "missing_checkpoint_artifacts": 0,
        "images": 0,
        "images_referenced": 0,
        "tool_output_refs": 0,
        "tool_output_bytes": 0,
        "missing_tool_output_files": 0,
        "missing_image_files": 0,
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
            artifacts = ((entry.get("details") or {}).get("agy") or {}).get("artifacts") or []
            counts["checkpoint_artifacts"] += len(artifacts)
            for artifact in artifacts:
                counts["checkpoint_artifact_bytes"] += int(artifact.get("bytes") or 0)
                candidate = Path(str(artifact.get("path") or ""))
                if not candidate.is_file() or candidate.stat().st_size != int(artifact.get("bytes") or -1):
                    counts["missing_checkpoint_artifacts"] += 1
        elif etype == "custom_message":
            counts["custom_messages"] += 1
        elif etype == "custom" and entry.get("customType") == "agy.image":
            images = (entry.get("data") or {}).get("images") or []
            counts["images_referenced"] += len(images)
            counts["missing_image_files"] += sum(
                1 for item in images if not Path(str(item.get("path") or "")).is_file()
            )
        elif etype == "custom" and entry.get("customType") == "agy.notice":
            counts["notices"] += 1
        elif etype == "custom" and entry.get("customType") == "agy.transcriptError":
            counts["transcript_errors"] += 1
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
                all_details = message.get("details") or {}
                if isinstance(all_details.get("diff"), str) and all_details["diff"].strip():
                    counts["edit_diffs"] += 1
                details = all_details.get("agy") or {}
                output_path = details.get("outputPath")
                if output_path:
                    counts["tool_output_refs"] += 1
                    counts["tool_output_bytes"] += int(details.get("outputBytes") or 0)
                    candidate = Path(str(output_path))
                    if not candidate.is_file() or candidate.stat().st_size != int(details.get("outputBytes") or -1):
                        counts["missing_tool_output_files"] += 1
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
        "user_messages": source["user_steps_with_content"],
        "assistant_messages": source["planner_steps_with_content"],
        "tool_calls": source["tool_calls"],
        "tool_calls_with_signature": source["signatures"],
        "signature_bytes": source["signature_bytes"],
        "thinking_blocks": source["thinking_blocks"],
        "thinking_chars": source["thinking_chars"],
        "tool_results": source["tool_result_steps"],
        "edit_diffs": source["edit_diffs"],
        "tool_output_refs": source["tool_output_files"],
        "tool_output_bytes": source["tool_output_bytes"],
        "custom_messages": source["system_steps_with_content"],
        "notices": source["notice_steps"],
        "transcript_errors": source["transcript_errors"],
        "compactions": source["summaries"],
        "summary_chars": source["summary_chars"],
        "checkpoint_artifacts": source["checkpoint_artifacts"],
        "checkpoint_artifact_bytes": source["checkpoint_artifact_bytes"],
        "images": expect_images,
    }
    for key, value in expected.items():
        actual = session.get(key, 0)
        if actual != value:
            problems.append(f"{key}: source={value} session={actual}")
    if session["unpaired_results"]:
        problems.append(f"unpaired tool results: {session['unpaired_results']}")
    if session["missing_image_files"]:
        problems.append(
            f"referenced image files missing on disk: {session['missing_image_files']}"
        )
    if session["missing_tool_output_files"]:
        problems.append(
            f"referenced tool output files missing or changed on disk: {session['missing_tool_output_files']}"
        )
    if session["missing_checkpoint_artifacts"]:
        problems.append(
            f"checkpoint artifacts missing or changed on disk: {session['missing_checkpoint_artifacts']}"
        )
    if writer_counts is not None and writer_counts.get("thinking_blocks") != source["thinking_blocks"]:
        problems.append("writer thinking block count disagrees with source")
    if writer_counts is not None and writer_counts.get("edit_diffs", 0) != source["edit_diffs"]:
        problems.append("writer edit diff count disagrees with source")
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
    normalized = _module_dir_from(Path(module))
    if normalized is None:
        return PiLoad(ok=False, error=f"not a Pi dist/core directory: {module}")
    node = shutil.which("node")
    if node is None:
        return PiLoad(ok=False, error="node executable not found")
    command = [node, str(NODE_SCRIPT), str(session_path), str(normalized)]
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
    if report.get("duplicateEntryIds"):
        problems.append(f"Pi reports duplicate entry ids: {report['duplicateEntryIds']}")
    if report.get("missingParents"):
        problems.append(f"Pi reports entries with missing parents: {report['missingParents']}")
    for compaction in report.get("compactions") or []:
        if not compaction.get("firstKeptResolves"):
            problems.append(f"compaction {compaction.get('id')} points at a missing firstKeptEntryId")
        if compaction.get("summaryStartsWithSummaryTag"):
            problems.append(f"compaction {compaction.get('id')} summary kept the <summary> wrapper")
    if not report.get("contextMessages"):
        problems.append("Pi built an empty context")
    return problems
