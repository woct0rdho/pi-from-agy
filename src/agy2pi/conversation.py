"""Conversation loading: ties the snapshot, transcript mirror and summary index together."""

from pathlib import Path

from . import store
from .model import Conversation
from .reader import (
    conversation_first_timestamp,
    link_tool_results,
    load_transcript,
    read_steps,
)


def load_conversation(
    conversation_id: str,
    root: Path | None = None,
    workdir: Path | None = None,
) -> tuple[Conversation, dict]:
    """Read one Antigravity conversation from a consistent snapshot (read-only on the store)."""
    root = store.store_root(str(root) if root else None)
    summaries = store.read_summaries(root)
    summary = summaries.get(conversation_id)
    db_path = root / "conversations" / f"{conversation_id}.db"
    if not db_path.exists():
        raise FileNotFoundError(f"conversation database not found: {db_path}")

    own_workdir = workdir is None
    if own_workdir:
        tmp = store.temp_workdir()
        workdir = Path(tmp.name)

    snapshot = store.snapshot_sqlite(db_path, workdir)
    full_transcript, _compact = store.transcript_paths(root, conversation_id)
    transcript = load_transcript(full_transcript)
    steps, read_stats = read_steps(snapshot, transcript, conversation_id, root)
    steps, link_stats = link_tool_results(steps, transcript)

    cwd, cwd_original = (summary.cwd if summary else (str(Path.home()), None))
    cwd_exists = Path(cwd).is_dir()
    if not cwd_exists:
        cwd_original = cwd_original or cwd
        cwd = str(Path.home())

    conversation = Conversation(
        id=conversation_id,
        title=summary.title if summary else "",
        cwd=cwd,
        cwd_original=cwd_original,
        created_at=conversation_first_timestamp(transcript)
        or (summary.last_modified if summary else None),
        updated_at=summary.last_modified if summary else None,
        steps=steps,
    )
    stats = {
        "read": read_stats,
        "link": link_stats,
        "transcript_records": len(transcript),
        "cwd_fallback": not cwd_exists,
        "summary_found": summary is not None,
        "task_logs": len(store.task_logs(root, conversation_id)),
    }
    if own_workdir:
        # The snapshot lives in a temp dir. Keep it until the process ends.
        conversation._tempdir = tmp  # type: ignore[attr-defined]
    return conversation, stats


def list_conversations(root: Path | None = None) -> list[dict]:
    root = store.store_root(str(root) if root else None)
    summaries = store.read_summaries(root)
    rows: list[dict] = []
    for db_path in store.conversation_dbs(root):
        conversation_id = db_path.stem
        summary = summaries.get(conversation_id)
        rows.append(
            {
                "conversation_id": conversation_id,
                "title": summary.title if summary else "",
                "steps": summary.step_count if summary else None,
                "updated": summary.last_modified if summary else None,
                "cwd": summary.cwd[0] if summary else None,
                "has_transcript": store.transcript_paths(root, conversation_id)[0].exists(),
                "task_logs": len(store.task_logs(root, conversation_id)),
                "size_bytes": db_path.stat().st_size,
            }
        )
    return rows
