"""Synthetic fixture: a miniature Antigravity store built from scratch (no real data)."""

import json
import sqlite3
from pathlib import Path

from agy2pi import protobuf as pb

CONVERSATION_ID = "11111111-2222-4333-8444-555555555555"
TASK_NUMBER = 1
SIGNATURE_BYTES = bytes(range(64)) * 3
MEDIA_STEP = 6


def _call(call_id: str, name: str, args: dict, signature: bytes | None = None) -> bytes:
    payload = (
        pb.encode_text_field(1, call_id)
        + pb.encode_text_field(2, name)
        + pb.encode_text_field(3, json.dumps(args))
    )
    if signature:
        payload += pb.encode_bytes_field(7, signature)
    return payload


def payload_field(step_type: int) -> int:
    return {14: 19, 15: 20, 23: 30, 101: 24, 132: 140}.get(step_type, 99)


def _step(step_type: int, status: int, payload: bytes, metadata: bytes = b"") -> bytes:
    return (
        pb.encode_varint_field(1, step_type)
        + pb.encode_varint_field(4, status)
        + (pb.encode_bytes_field(5, metadata) if metadata else b"")
        + pb.encode_bytes_field(payload_field(step_type), payload)
    )


def _call_ref(call_id: str, name: str) -> bytes:
    """Metadata field 4 repeats the call a generic-tool step answers."""
    return pb.encode_bytes_field(4, pb.encode_text_field(1, call_id) + pb.encode_text_field(2, name))


def _result(text: str, reflection: str = "Path") -> bytes:
    return pb.encode_bytes_field(
        1, pb.encode_text_field(1, reflection) + pb.encode_text_field(2, f'"{reflection.lower()}"')
    ) + pb.encode_bytes_field(2, pb.encode_text_field(1, text))


def build_store(root: Path) -> dict:
    """Create conversations/, conversation_summaries.db, transcript and task logs."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "conversations").mkdir(exist_ok=True)
    brain = root / "brain" / CONVERSATION_ID / ".system_generated"
    (brain / "logs" / "media").mkdir(parents=True, exist_ok=True)
    (brain / "tasks").mkdir(parents=True, exist_ok=True)

    media = brain / "logs" / "media" / f"step_{MEDIA_STEP}_media_0.png"
    media.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)

    summary_text = "<summary>\n## Goal\nFinish the fixture.\n</summary>"
    planner_signed = (
        pb.encode_text_field(3, "I will read the fixture file first.")
        + pb.encode_text_field(6, "msg-1")
        + pb.encode_bytes_field(
            7,
            _call(
                "call_read_1",
                "read_file",
                {"Path": "fixture.txt", "StartLine": 1, "EndLine": 20},
                SIGNATURE_BYTES,
            ),
        )
        + pb.encode_bytes_field(
            7, _call("call_run_1", "run_command", {"CommandLine": "inspect the fixture"})
        )
    )
    final_answer = pb.encode_text_field(1, "Done.") + pb.encode_text_field(6, "msg-3")

    steps: list[tuple[int, int, bytes, bytes]] = [
        (14, 3, pb.encode_text_field(2, "Please inspect the fixture."), b""),
        (15, 3, planner_signed, b""),
        (132, 3, _result("line one\nline two"), _call_ref("call_read_1", "read_file")),
        (132, 3, _result("dispatched", "CommandLine"), _call_ref("call_run_1", "run_command")),
        (101, 3, pb.encode_text_field(1, "All background tasks stopped."), b""),
        (15, 3, pb.encode_text_field(1, "Here is the rendered image.") + pb.encode_text_field(6, "msg-2"), b""),
        (
            132,
            3,
            pb.encode_bytes_field(2, pb.encode_text_field(1, "captured")),
            _call_ref("call_image_1", "screenshot"),
        ),
        (23, 3, pb.encode_varint_field(1, 12) + pb.encode_text_field(5, summary_text) + pb.encode_varint_field(12, 7), b""),
        (15, 3, final_answer, b""),
        (17, 5, pb.encode_text_field(24, "Individual quota reached."), b""),
    ]

    db_path = root / "conversations" / f"{CONVERSATION_ID}.db"
    if db_path.exists():
        db_path.unlink()
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        create table trajectory_meta (trajectory_id text, cascade_id text, trajectory_type integer, source integer, primary key (trajectory_id));
        create table steps (idx integer, step_type integer not null default 0, status integer not null default 0,
                            metadata blob, error_details blob, step_payload blob, step_format integer not null default 0,
                            primary key (idx));
        create table parent_references (idx integer, data blob, primary key (idx));
        """
    )
    con.execute("insert into trajectory_meta values (?,?,?,?)", ("traj-1", CONVERSATION_ID, 4, 17))
    for idx, (step_type, status, payload, metadata) in enumerate(steps):
        con.execute(
            "insert into steps (idx, step_type, status, metadata, step_payload) values (?,?,?,?,?)",
            (idx, step_type, status, metadata, _step(step_type, status, payload, metadata)),
        )
    con.commit()
    con.close()

    summaries = root / "conversation_summaries.db"
    if summaries.exists():
        summaries.unlink()
    con = sqlite3.connect(summaries)
    con.executescript(
        """
        create table conversation_summaries (conversation_id text primary key, title text not null default '',
            preview text not null default '', step_count integer not null default 0,
            last_modified_time datetime not null, workspace_uris text not null, status text not null default '',
            source text not null default '', killed numeric not null default false,
            last_user_input_step_index integer not null default -1);
        """
    )
    con.execute(
        "insert into conversation_summaries values (?,?,?,?,?,?,?,?,?,?)",
        (
            CONVERSATION_ID,
            "Fixture conversation",
            "preview",
            len(steps),
            "2026-01-02T03:04:05+00:00",
            json.dumps([root.as_uri()]),
            "CASCADE_RUN_STATUS_IDLE",
            "CLI",
            0,
            0,
        ),
    )
    con.commit()
    con.close()

    transcript = brain / "logs" / "transcript_full.jsonl"
    records = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-01-02T03:04:05Z",
            "content": "Please inspect the fixture.",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-01-02T03:04:06Z",
            "model": "gemini-4-neon-high",
            "input_tokens": 100,
            "output_tokens": 20,
            "cache_read_tokens": 0,
            "tool_calls": [
                {"name": "read_file", "args": {"Path": "fixture.txt"}},
                {"name": "run_command", "args": {"CommandLine": "inspect the fixture"}},
            ],
        },
        {
            "step_index": 4,
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "created_at": "2026-01-02T03:04:07Z",
            "content": "All background tasks stopped.",
        },
        {
            "step_index": MEDIA_STEP,
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2026-01-02T03:04:08Z",
            "content": "captured",
            "media": [{"mime_type": "image/png", "uri": media.as_uri()}],
        },
        {
            "step_index": 7,
            "type": "CHECKPOINT",
            "status": "DONE",
            "created_at": "2026-01-02T03:04:09Z",
            "input_tokens": 900,
            "output_tokens": 120,
            "cache_read_tokens": 7000,
            "content": "# Resuming from a compaction\n\n<summary>\n## Goal\nFinish the fixture.\n</summary>\n",
        },
        {
            "step_index": 8,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-01-02T03:04:10Z",
            "model": "gemini-4-neon-xhigh",
            "input_tokens": 50,
            "output_tokens": 5,
            "cache_read_tokens": 0,
        },
    ]
    transcript.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")

    (brain / "tasks" / f"task-{TASK_NUMBER}.log").write_text("subagent finished: 42\n", encoding="utf-8")
    return {
        "root": root,
        "conversation_id": CONVERSATION_ID,
        "signature_bytes": SIGNATURE_BYTES,
        "media_path": media,
        "summary_text": summary_text,
        "task_number": TASK_NUMBER,
        "steps": len(steps),
    }
