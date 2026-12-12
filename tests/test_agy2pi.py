"""Tests for agy2pi: readers, mapping, writer, compaction anchors, subagents, Pi load."""

import base64
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fixture import CONVERSATION_ID, SIGNATURE_BYTES, TASK_NUMBER, build_store  # noqa: E402

from agy2pi import store, verify  # noqa: E402
from agy2pi.cli import _order_targets  # noqa: E402
from agy2pi.edit_diff import build_edit_diff, render_file_edits  # noqa: E402
from agy2pi.conversation import load_conversation  # noqa: E402
from agy2pi.map_tools import map_call, split_model  # noqa: E402
from agy2pi.model import Call, Conversation, Step  # noqa: E402
from agy2pi.pi_writer import SessionWriteConflict, mangle_cwd, write_session  # noqa: E402
from agy2pi.reader import _decode_notice, _decode_user_text, load_transcript  # noqa: E402
from agy2pi.subagents import collect_tasks, write_subagent_sessions  # noqa: E402
from agy2pi import protobuf as pb  # noqa: E402
from agy2pi.validate import check_edit_diffs, check_transcript_alignment  # noqa: E402


@pytest.fixture()
def fixture_store(tmp_path):
    root = tmp_path / "store"
    info = build_store(root)
    yield info


def _read_entries(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.mark.parametrize(
    "runtime,expected",
    [
        ("gemini-4-neon-high", ("gemini-4-neon", "high")),
        ("gemini-4-hydrogen-tiered-high", ("gemini-4-hydrogen", "high")),
        ("gemini-3.7-flash-tiered", ("gemini-3.7-flash", None)),
        ("claude-sonnet-4-6", ("claude-sonnet-4-6", None)),
        ("gemini-4-neon-xhigh", ("gemini-4-neon", "xhigh")),
    ],
)
def test_split_model(runtime, expected):
    assert split_model(runtime) == expected


def test_map_call_renames_and_keeps_source_fields():
    read = map_call(Call(id="c1", name="read_file", arguments={"Path": "a.ts", "StartLine": 10, "EndLine": 19}), True)
    assert read.name == "read"
    assert read.arguments == {"path": "a.ts", "offset": 10, "limit": 10}

    run = map_call(
        Call(id="c2", name="run_command", arguments={"CommandLine": "ls", "WaitMsBeforeAsync": 5000}),
        True,
        "powershell",
    )
    assert run.name == "powershell"
    assert run.arguments["command"] == "ls"
    assert run.arguments["_agy"] == {"WaitMsBeforeAsync": 5000}

    run_bash = map_call(
        Call(id="c2b", name="run_command", arguments={"CommandLine": "ls", "TimeoutMs": 1500}),
        True,
        "bash",
    )
    assert run_bash.name == "bash"
    assert run_bash.arguments == {"command": "ls", "timeout": 1.5}

    edit = map_call(Call(id="c3", name="edit_file", arguments={"Path": "a.ts", "Target": "x", "Replacement": "y"}), True)
    assert edit.name == "edit"
    assert edit.arguments == {"path": "a.ts", "edits": [{"oldText": "x", "newText": "y"}]}

    multi = map_call(
        Call(
            id="c3b",
            name="edit_file",
            arguments={
                "Path": "a.ts",
                "Edits": [
                    {"Target": "x", "Replacement": "y"},
                    {"Target": "z", "Replacement": "w"},
                ],
            },
        ),
        True,
    )
    assert multi.name == "edit"
    assert multi.arguments == {
        "path": "a.ts",
        "edits": [{"oldText": "x", "newText": "y"}, {"oldText": "z", "newText": "w"}],
    }

    untouched = map_call(Call(id="c4", name="update_steps", arguments={"steps": []}), True)
    assert untouched.name == "update_steps"

    verbatim = map_call(Call(id="c5", name="read_file", arguments={"Path": "a.ts"}), False)
    assert verbatim.name == "read_file"
    assert verbatim.arguments == {"Path": "a.ts"}


def test_uri_to_path_keeps_platform_absolute_paths():
    if os.name == "nt":
        assert store.uri_to_path("file:///C:/Users/me/project") == "C:\\Users\\me\\project"
        assert store.uri_to_path("file:///C:/Users/me/My%20Project") == "C:\\Users\\me\\My Project"
        assert store.uri_to_path("C:\\Users\\me\\project") == "C:\\Users\\me\\project"
    else:
        assert store.uri_to_path("file:///home/user/project") == "/home/user/project"
        assert store.uri_to_path("file:///home/user/My%20Project") == "/home/user/My Project"
        assert store.uri_to_path("/home/user/project") == "/home/user/project"
    assert store.uri_to_path("") == ""


def test_build_edit_diff_contains_the_changed_text():
    diff, patch, first = build_edit_diff(
        [{"oldText": "alpha\nbeta\ngamma", "newText": "alpha\nBETA\ngamma"}],
        "example.py",
        10,
    )
    assert "-  11 beta" in diff
    assert "+  11 BETA" in diff
    assert "   10 alpha" in diff
    assert first == 11
    assert "--- example.py" in patch


def test_file_edit_line_types_become_pi_diff_lines():
    diff, patch, first = render_file_edits(
        [
            {
                "path": "example.py",
                "lineCount": 4,
                "lines": [
                    {"type": 3, "text": "a"},
                    {"type": 2, "text": "b"},
                    {"type": 1, "text": "c"},
                    {"type": 3, "text": "d"},
                ],
            }
        ]
    )
    assert diff.splitlines() == ["    1 a", "-   2 b", "+   2 c", "    3 d"]
    assert first == 2
    assert "--- example.py" in patch


def test_transcript_keeps_retry_errors_with_the_latest_result(tmp_path):
    path = tmp_path / "transcript.jsonl"
    records = [
        {"step_index": 5, "type": "ERROR_MESSAGE", "status": "DONE", "error": "boom"},
        {"step_index": 5, "type": "GENERIC", "status": "DONE", "content": "ok"},
    ]
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
    record = load_transcript(path)[5]
    assert record.content == "ok"
    assert record.errors == ["boom"]


def test_nested_user_wrapper_is_unwrapped():
    inner = pb.encode_text_field(1, "Review this repo.")
    assert _decode_user_text({3: [inner]}) == "Review this repo."
    assert _decode_user_text({2: [b"plain text"], 3: [inner]}) == "plain text"


def test_nested_notice_is_unwrapped():
    details = (
        pb.encode_text_field(1, "Individual quota reached.")
        + pb.encode_text_field(2, "RESOURCE_EXHAUSTED")
        + pb.encode_text_field(3, "HTTP 429 Too Many Requests")
        + pb.encode_varint_field(7, 429)
    )
    outer = pb.encode_bytes_field(3, details)
    payload = pb.encode_bytes_field(24, outer)
    text, detail, code = _decode_notice(payload)
    assert text == "Individual quota reached."
    assert detail == "HTTP 429 Too Many Requests"
    assert code == 429


def test_message_metadata_recovers_a_pruned_signature(fixture_store):
    root = fixture_store["root"]
    signature = bytes(range(16))
    messages = root / "brain" / CONVERSATION_ID / ".system_generated" / "messages"
    messages.mkdir(parents=True, exist_ok=True)
    payload = {
        "sourceMetadata": {
            "tool": {
                "stepIndex": 3,
                "toolCall": {
                    "id": "call_run_1",
                    "name": "run_command",
                    "argumentsJson": json.dumps({"CommandLine": "inspect the fixture"}),
                    "thinkingSignature": base64.b64encode(signature).decode("ascii"),
                },
            }
        }
    }
    (messages / "message.json").write_text(json.dumps(payload), encoding="utf-8")

    conversation, stats = load_conversation(CONVERSATION_ID, root=root)
    call = next(c for step in conversation.steps for c in step.calls if c.id == "call_run_1")
    assert call.signature == signature
    assert stats["messages"]["signatures_recovered"] == 1
    assert stats["messages"]["signature_conflicts"] == 0


def test_transcript_alignment_detects_a_tampered_result(fixture_store, tmp_path):
    root = fixture_store["root"]
    conversation, _ = load_conversation(CONVERSATION_ID, root=root)
    written = write_session(conversation, tmp_path / "sessions")
    assert check_transcript_alignment(conversation, written.path, conversation._transcript) == []

    lines = written.path.read_text(encoding="utf-8").splitlines()
    for index, line in enumerate(lines):
        entry = json.loads(line)
        if (
            entry.get("type") == "message"
            and entry["message"].get("role") == "toolResult"
            and entry["message"].get("toolCallId") == "call_image_1"
        ):
            entry["message"]["content"] = [{"type": "text", "text": "tampered"}]
            lines[index] = json.dumps(entry, ensure_ascii=False)
            break
    written.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    problems = check_transcript_alignment(conversation, written.path, conversation._transcript)
    assert any("differs from transcript" in problem for problem in problems)


def test_find_session_manager_module_from_env(tmp_path, monkeypatch):
    core = tmp_path / "package" / "dist" / "core"
    core.mkdir(parents=True)
    (core / "session-manager.js").write_text("export class SessionManager {}\n", encoding="utf-8")
    (tmp_path / "package" / "package.json").write_text('{"version": "9.9.9"}', encoding="utf-8")
    monkeypatch.setenv("PI_SESSION_MANAGER", str(core))
    verify.clear_module_cache()
    try:
        assert verify.find_session_manager_module() == str(core)
    finally:
        verify.clear_module_cache()


def test_mangle_cwd_matches_pi_layout():
    assert mangle_cwd(r"C:\pi-antigravity") == "--C--pi-antigravity--"
    assert mangle_cwd("/home/user/project") == "--home-user-project--"


def test_nested_conversations_are_converted_after_their_parents():
    parents = {"parent": None, "child": "parent", "grandchild": "child", "other": None}
    ordered = _order_targets(["child", "grandchild", "other", "parent"], parents)
    assert ordered.index("parent") < ordered.index("child") < ordered.index("grandchild")


def test_parent_session_is_written_into_the_header(fixture_store, tmp_path):
    conversation, _ = load_conversation(CONVERSATION_ID, root=fixture_store["root"])
    written = write_session(conversation, tmp_path / "sessions", parent_session="/tmp/parent.jsonl")
    header = _read_entries(written.path)[0]
    assert header["parentSession"] == "/tmp/parent.jsonl"


def test_conversion_preserves_everything(fixture_store, tmp_path):
    root = fixture_store["root"]
    conversation, stats = load_conversation(CONVERSATION_ID, root=root)
    assert stats["read"]["rows"] == fixture_store["steps"]
    written = write_session(conversation, tmp_path / "sessions", image_mode="inline")
    entries = _read_entries(written.path)

    header = entries[0]
    assert header["type"] == "session"
    assert header["version"] == 3
    assert header["id"] == CONVERSATION_ID
    assert header["cwd"] == str(root)

    types = [entry["type"] for entry in entries]
    assert types.count("compaction") == 1
    assert types.count("custom_message") == 1
    assert types.count("model_change") == 2  # high tier, then xhigh tier
    assert types.count("thinking_level_change") == 2

    # user turn
    user = next(e for e in entries if e["type"] == "message" and e["message"]["role"] == "user")
    assert user["message"]["content"] == "Please inspect the fixture."

    # thinking + signed tool call, renamed to Pi vocabulary
    assistant = next(
        e
        for e in entries
        if e["type"] == "message"
        and e["message"]["role"] == "assistant"
        and e["message"]["content"][0]["type"] == "thinking"
    )
    content = assistant["message"]["content"]
    assert content[0] == {"type": "thinking", "thinking": "I will read the fixture file first."}
    call = content[1]
    assert call["type"] == "toolCall"
    assert call["name"] == "read"
    assert call["id"] == "call_read_1"
    assert base64.b64decode(call["thoughtSignature"]) == SIGNATURE_BYTES
    assert assistant["message"]["model"] == "gemini-4-neon"
    assert assistant["message"]["responseModel"] == "gemini-4-neon-high"
    assert assistant["message"]["stopReason"] == "toolUse"
    assert assistant["message"]["usage"]["input"] == 100

    # tool results, including the orphan whose call had to be recorded explicitly
    results = [e for e in entries if e["type"] == "message" and e["message"]["role"] == "toolResult"]
    assert len(results) == 3
    paired_ids = {
        block["id"]
        for entry in entries
        if entry["type"] == "message" and entry["message"]["role"] == "assistant"
        for block in entry["message"]["content"]
        if block["type"] == "toolCall"
    }
    for result in results:
        assert result["message"]["toolCallId"] in paired_ids
    image_result = next(r for r in results if r["message"]["toolCallId"] == "call_image_1")
    assert any(block["type"] == "image" for block in image_result["message"]["content"])
    # A successfully started background task stays RUNNING in the mirror. Not an error.
    assert image_result["message"]["isError"] is False

    # compaction: wrapper stripped, anchor resolves to the turn in progress
    compaction = next(e for e in entries if e["type"] == "compaction")
    assert "<summary>" not in compaction["summary"]
    assert compaction["summary"].startswith("## Goal")
    assert compaction["tokensBefore"] == 7900
    assert "details" not in compaction
    entry_ids = {e.get("id") for e in entries if isinstance(e.get("id"), str)}
    assert compaction["firstKeptEntryId"] in entry_ids
    anchor_entry = next(e for e in entries if e.get("id") == compaction["firstKeptEntryId"])
    assert anchor_entry["type"] == "custom_message" or anchor_entry["message"]["role"] == "user"

    # No converter-specific entries: the system message is a native custom_message and the
    # quota notice (which Antigravity never showed the model) is not a message at all.
    assert not [e for e in entries if e["type"] == "custom"]
    assert not [e for e in entries if e["type"] == "usage"]
    system_messages = [e for e in entries if e["type"] == "custom_message"]
    assert system_messages and system_messages[0]["customType"] == "antigravity.notice"
    assert system_messages[0]["content"] == "All background tasks stopped."
    assert not any("quota" in json.dumps(e).lower() for e in entries)


def test_audit_and_pi_load_agree(fixture_store, tmp_path):
    root = fixture_store["root"]
    conversation, _ = load_conversation(CONVERSATION_ID, root=root)
    written = write_session(conversation, tmp_path / "sessions", image_mode="inline")

    result = verify.audit(conversation, written.path, written.written)
    assert result.ok, result.problems

    load = verify.pi_load(written.path)
    if not load.ok:
        pytest.skip(f"Pi SessionManager unavailable: {load.error}")
    report = load.report
    assert report["jsonErrors"] == 0
    assert report["thinkingBlocks"] == 1
    assert report["toolCalls"] == result.session["tool_calls"]
    assert report["unpairedResults"] == 0
    assert report["contextMessages"] > 0
    assert report["compactions"][0]["firstKeptResolves"] is True
    assert report["compactions"][0]["summaryStartsWithSummaryTag"] is False
    assert verify.compare_with_pi(result, report) == []


def test_images_are_inline_content_blocks(fixture_store, tmp_path):
    root = fixture_store["root"]
    conversation, _ = load_conversation(CONVERSATION_ID, root=root)
    written = write_session(conversation, tmp_path / "sessions")
    entries = _read_entries(written.path)
    assert not [e for e in entries if e.get("customType") == "agy.image"]
    image_result = next(
        e
        for e in entries
        if e.get("type") == "message"
        and e["message"].get("role") == "toolResult"
        and e["message"].get("toolCallId") == "call_image_1"
    )
    images = [block for block in image_result["message"]["content"] if block.get("type") == "image"]
    assert images and base64.b64decode(images[0]["data"])[:4] == b"\x89PNG"
    assert written.skipped_images == []

    result = verify.audit(conversation, written.path, written.written)
    assert result.ok, result.problems


def test_audit_flags_a_lost_signature(fixture_store, tmp_path):
    root = fixture_store["root"]
    conversation, _ = load_conversation(CONVERSATION_ID, root=root)
    written = write_session(conversation, tmp_path / "sessions")
    damaged = written.path.with_name("damaged.jsonl")
    lines = written.path.read_text(encoding="utf-8").splitlines()
    target = None
    for index, line in enumerate(lines):
        entry = json.loads(line)
        if entry.get("type") != "message" or entry["message"]["role"] != "assistant":
            continue
        if any(block.get("type") == "toolCall" and block.get("thoughtSignature") for block in entry["message"]["content"]):
            target = index
            break
    assert target is not None
    payload = json.loads(lines[target])
    for block in payload["message"]["content"]:
        if block.get("type") == "toolCall":
            block.pop("thoughtSignature", None)
    lines[target] = json.dumps(payload, ensure_ascii=False)
    damaged.write_text("\n".join(lines) + "\n", encoding="utf-8")

    result = verify.audit(conversation, damaged, {})
    assert not result.ok
    assert any("tool_calls_with_signature" in problem for problem in result.problems)


def test_subagent_child_sessions(fixture_store, tmp_path):
    root = fixture_store["root"]
    conversation, _ = load_conversation(CONVERSATION_ID, root=root)
    written = write_session(conversation, tmp_path / "sessions")

    counters = conversation_counters = written.counters
    tasks = collect_tasks(conversation, store.task_logs(root, CONVERSATION_ID), counters)
    assert len(tasks) == 1
    assert tasks[0].task_number == TASK_NUMBER
    assert tasks[0].brief and "fixture" in tasks[0].brief.lower()

    children, child_problems = write_subagent_sessions(conversation, tasks, written.path, counters)
    assert child_problems == []
    assert len(children) == 1
    child_path = children[TASK_NUMBER]
    child_entries = _read_entries(child_path)
    assert child_entries[0]["parentSession"] == str(written.path)
    names = [e.get("name") for e in child_entries if e["type"] == "session_info"]
    assert names == [f"subagent task-{TASK_NUMBER}"]
    roles = [e["message"]["role"] for e in child_entries if e["type"] == "message"]
    assert roles == ["user", "assistant"]
    assistant = next(e for e in child_entries if e["type"] == "message" and e["message"]["role"] == "assistant")
    assert assistant["message"]["content"][0]["text"].startswith("subagent finished")
    load = verify.pi_load(child_path)
    if load.ok:
        assert load.report["contextMessages"] == 2
    assert conversation_counters.conversions.get("subagent_sessions") == 1

def test_edit_result_gets_a_pi_renderable_diff(tmp_path):
    conversation = Conversation(
        id="edit-session",
        title="edit",
        cwd=str(tmp_path),
        cwd_original=None,
        created_at="2026-01-01T00:00:00Z",
        updated_at=None,
        steps=[
            Step(
                idx=0,
                kind="planner",
                status=3,
                created_at="2026-01-01T00:00:01Z",
                calls=[
                    Call(
                        id="call_edit_1",
                        name="edit_file",
                        arguments={"Path": "a.py", "Target": "old\nvalue", "Replacement": "new\nvalue"},
                    )
                ],
            ),
            Step(
                idx=1,
                kind="tool_result",
                status=3,
                created_at="2026-01-01T00:00:02Z",
                text="Made 1 replacement in a.py starting at line 4",
                result_call_id="call_edit_1",
                result_call_name="edit_file",
            ),
        ],
    )
    written = write_session(conversation, tmp_path / "sessions")
    result = next(
        entry for entry in _read_entries(written.path) if entry.get("type") == "message" and entry["message"]["role"] == "toolResult"
    )
    assert result["message"]["toolName"] == "edit"
    details = result["message"]["details"]
    assert set(details) == {"diff", "patch", "firstChangedLine"}
    assert "-   4 old" in details["diff"]
    assert "+   4 new" in details["diff"]
    assert "--- a.py" in details["patch"]


def test_file_edit_data_takes_priority_over_arguments(tmp_path):
    conversation = Conversation(
        id="edit-fileedit",
        title="edit",
        cwd=str(tmp_path),
        cwd_original=None,
        created_at="2026-01-01T00:00:00Z",
        updated_at=None,
        steps=[
            Step(
                idx=0,
                kind="planner",
                status=3,
                created_at="2026-01-01T00:00:01Z",
                calls=[
                    Call(
                        id="call_edit_2",
                        name="edit_file",
                        arguments={"Path": "a.py", "Target": "x", "Replacement": "y"},
                    )
                ],
            ),
            Step(
                idx=1,
                kind="tool_result",
                status=3,
                created_at="2026-01-01T00:00:02Z",
                text="Edited a.py",
                result_call_id="call_edit_2",
                result_call_name="edit_file",
                file_edits=[
                    {
                        "path": "a.py",
                        "lineCount": 3,
                        "added": 1,
                        "removed": 1,
                        "lines": [
                            {"type": 3, "text": "before"},
                            {"type": 2, "text": "old"},
                            {"type": 1, "text": "new"},
                            {"type": 3, "text": "after"},
                        ],
                    }
                ],
            ),
        ],
    )
    written = write_session(conversation, tmp_path / "sessions")
    result = next(
        entry for entry in _read_entries(written.path) if entry.get("type") == "message" and entry["message"]["role"] == "toolResult"
    )
    details = result["message"]["details"]
    assert set(details) == {"diff", "patch", "firstChangedLine"}
    assert details["diff"].splitlines() == ["    1 before", "-   2 old", "+   2 new", "    3 after"]
    assert details["firstChangedLine"] == 2


def test_reconvert_is_idempotent(fixture_store, tmp_path):
    conversation, _ = load_conversation(CONVERSATION_ID, root=fixture_store["root"])
    first = write_session(conversation, tmp_path / "sessions")
    before = first.path.read_bytes()

    second = write_session(conversation, tmp_path / "sessions")
    assert second.state == "unchanged"
    assert second.path == first.path
    assert first.path.read_bytes() == before
    assert len(list((tmp_path / "sessions").rglob("*.jsonl"))) == 1
    assert not list((tmp_path / "sessions").rglob("*.agy2pi.json"))


def _append_entry(path: Path) -> bytes:
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    parent = json.loads(lines[-1])["id"]
    entry = {
        "type": "message",
        "id": "aaaaaaa1",
        "parentId": parent,
        "timestamp": "2026-12-12T00:00:00.000Z",
        "message": {"role": "user", "content": "continued in Pi", "timestamp": 1765497600000},
    }
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(entry) + "\n")
    return path.read_bytes()


def test_pi_appends_survive_when_antigravity_has_nothing_new(fixture_store, tmp_path):
    conversation, _ = load_conversation(CONVERSATION_ID, root=fixture_store["root"])
    written = write_session(conversation, tmp_path / "sessions")
    after_append = _append_entry(written.path)

    again = write_session(conversation, tmp_path / "sessions")
    assert again.state == "unchanged"
    assert written.path.read_bytes() == after_append
    assert "continued in Pi" in written.path.read_text(encoding="utf-8")


def test_new_steps_append_without_rewriting_the_common_prefix(fixture_store, tmp_path):
    conversation, _ = load_conversation(CONVERSATION_ID, root=fixture_store["root"])
    written = write_session(conversation, tmp_path / "sessions")
    before = written.path.read_bytes()
    before_entries = len(_read_entries(written.path))
    context_before = (verify.pi_load(written.path).report or {}).get("contextMessages")
    conversation.steps.append(
        Step(idx=900, kind="user", status=3, created_at="2026-01-02T00:00:00Z", text="a late follow-up question")
    )

    merged = write_session(conversation, tmp_path / "sessions")
    assert merged.state == "appended"
    assert merged.appended_from == 900
    after = written.path.read_bytes()
    assert after.startswith(before)
    assert b"a late follow-up question" in after
    entries = _read_entries(written.path)
    assert len(entries) > before_entries
    assert entries[-1]["parentId"] == entries[-2]["id"]
    load = verify.pi_load(written.path)
    if load.ok:
        assert load.report["missingParents"] == 0
        assert load.report["contextMessages"] == context_before + 1


def test_both_sides_growing_creates_a_sibling_branch(fixture_store, tmp_path):
    conversation, _ = load_conversation(CONVERSATION_ID, root=fixture_store["root"])
    written = write_session(conversation, tmp_path / "sessions")
    imported_tip = _read_entries(written.path)[-1]["id"]
    after_pi = _append_entry(written.path)
    pi_tip = _read_entries(written.path)[-1]["id"]
    context_before = (verify.pi_load(written.path).report or {}).get("contextMessages")
    conversation.steps.append(
        Step(idx=901, kind="user", status=3, created_at="2026-01-03T00:00:00Z", text="written after the Pi continuation")
    )

    merged = write_session(conversation, tmp_path / "sessions")
    assert merged.state == "branched"
    assert written.path.read_bytes().startswith(after_pi)
    entries = _read_entries(written.path)
    assert entries[-1]["type"] == "label"
    assert entries[-1]["label"] == "antigravity import"
    assert entries[-1]["parentId"] == pi_tip
    assert not [e for e in entries if e["type"] == "custom"]
    new_user = next(
        entry for entry in entries if (entry.get("message") or {}).get("content") == "written after the Pi continuation"
    )
    assert new_user["parentId"] == imported_tip
    assert "continued in Pi" in written.path.read_text(encoding="utf-8")

    load = verify.pi_load(written.path)
    assert load.ok, load.error
    assert load.report["duplicateEntryIds"] == 0
    assert load.report["missingParents"] == 0
    # The label is the leaf on Pi's line, so Pi's context does not gain the sibling branch.
    assert load.report["contextMessages"] == context_before


def test_source_growth_after_pi_continuation_returns_to_the_antigravity_branch(fixture_store, tmp_path):
    conversation, _ = load_conversation(CONVERSATION_ID, root=fixture_store["root"])
    written = write_session(conversation, tmp_path / "sessions")
    conversation.steps.append(
        Step(idx=902, kind="user", status=3, created_at="2026-01-04T00:00:00Z", text="first merged turn")
    )
    assert write_session(conversation, tmp_path / "sessions").state == "appended"
    _append_entry(written.path)
    conversation.steps.append(
        Step(idx=903, kind="user", status=3, created_at="2026-01-05T00:00:00Z", text="second merged turn")
    )

    merged = write_session(conversation, tmp_path / "sessions")
    assert merged.state == "branched"
    entries = _read_entries(written.path)
    second = next(
        entry for entry in entries if (entry.get("message") or {}).get("content") == "second merged turn"
    )
    first = next(
        entry for entry in entries if (entry.get("message") or {}).get("content") == "first merged turn"
    )
    # The new segment continues the earlier merge's branch, not the Pi append.
    assert second["parentId"] == first["id"]


def test_child_continuation_is_left_alone_and_missing_children_return(fixture_store, tmp_path):
    conversation, _ = load_conversation(CONVERSATION_ID, root=fixture_store["root"])
    written = write_session(conversation, tmp_path / "sessions")
    counters = written.counters
    tasks = collect_tasks(conversation, store.task_logs(fixture_store["root"], CONVERSATION_ID), counters)
    children, problems = write_subagent_sessions(conversation, tasks, written.path, counters)
    assert problems == [] and TASK_NUMBER in children
    child = children[TASK_NUMBER]
    after_append = _append_entry(child)

    again, child_problems = write_subagent_sessions(conversation, tasks, written.path, counters)
    assert len(child_problems) == 1 and f"task-{TASK_NUMBER}" in child_problems[0]
    assert child.read_bytes() == after_append

    child.unlink()
    recreated, recreated_problems = write_subagent_sessions(conversation, tasks, written.path, counters)
    assert recreated_problems == []
    assert TASK_NUMBER in recreated
    assert "continued in Pi" not in child.read_text(encoding="utf-8")


def test_modified_imported_entries_are_not_touched(fixture_store, tmp_path):
    conversation, _ = load_conversation(CONVERSATION_ID, root=fixture_store["root"])
    written = write_session(conversation, tmp_path / "sessions")
    lines = written.path.read_text(encoding="utf-8").splitlines()
    for index, line in enumerate(lines):
        entry = json.loads(line)
        if entry.get("type") == "message" and entry.get("message", {}).get("role") == "user":
            entry["message"]["content"] = "edited by hand"
            lines[index] = json.dumps(entry, ensure_ascii=False)
            break
    else:
        raise AssertionError("no user message in the fixture session")
    written.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    before = written.path.read_bytes()

    with pytest.raises(SessionWriteConflict):
        write_session(conversation, tmp_path / "sessions")
    assert written.path.read_bytes() == before


def test_write_file_edits_do_not_require_an_edit_diff(tmp_path):
    conversation = Conversation(
        id="write-session",
        title="write",
        cwd=str(tmp_path),
        cwd_original=None,
        created_at="2026-01-01T00:00:00Z",
        updated_at=None,
        steps=[
            Step(
                idx=0,
                kind="planner",
                status=3,
                created_at="2026-01-01T00:00:01Z",
                calls=[Call(id="call_write_1", name="write_file", arguments={"Path": "a.py", "Content": "line\n"})],
            ),
            Step(
                idx=1,
                kind="tool_result",
                status=3,
                created_at="2026-01-01T00:00:02Z",
                text="Created a.py",
                result_call_id="call_write_1",
                result_call_name="write_file",
                file_edits=[{"path": "a.py", "lineCount": 1, "added": 1, "removed": 0,
                             "lines": [{"type": 1, "text": "line"}]}],
            ),
        ],
    )
    written = write_session(conversation, tmp_path / "sessions")
    assert check_edit_diffs(conversation, written.path) == []