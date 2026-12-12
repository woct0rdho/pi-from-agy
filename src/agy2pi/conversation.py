"""Conversation loading: ties the snapshot, transcript mirror and summary index together."""

from pathlib import Path

from . import store
from .model import Conversation
from .reader import (
    apply_message_calls,
    conversation_first_timestamp,
    link_tool_results,
    load_message_calls,
    load_transcript,
    read_lineage,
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
    message_calls = load_message_calls(root, conversation_id)
    message_stats = apply_message_calls(steps, message_calls)

    cwd, cwd_original = (summary.cwd if summary else (str(Path.home()), None))
    cwd_exists = Path(cwd).is_dir()
    if not cwd_exists:
        cwd_original = cwd_original or cwd
        cwd = str(Path.home())

    provenance: dict = {
        "parentConversationId": summary.parent_conversation_id if summary else None,
        "nestingDepth": summary.nesting_depth if summary else 0,
        "agentName": summary.agent_name if summary else "",
        "projectId": summary.project_id if summary else "",
        "appDataDir": summary.app_data_dir if summary else "",
        "status": summary.status if summary else "",
        "source": summary.source if summary else "",
        "preview": summary.preview if summary else "",
        "killed": summary.killed if summary else False,
        "lastUserInputStepIndex": summary.last_user_input_step_index if summary else -1,
        "lastUserInputTime": summary.last_user_input_time if summary else None,
    }
    provenance.update(read_lineage(snapshot))
    children = [
        {
            "conversationId": item.conversation_id,
            "title": item.title,
            "stepCount": item.step_count,
            "nestingDepth": item.nesting_depth,
            "agentName": item.agent_name,
            "lastModified": item.last_modified,
        }
        for item in sorted(summaries.values(), key=lambda value: value.conversation_id)
        if item.parent_conversation_id == conversation_id
    ]
    if children:
        provenance["childConversations"] = children
    provenance = {key: value for key, value in provenance.items() if value not in (None, "", False, -1)}

    conversation = Conversation(
        id=conversation_id,
        title=summary.title if summary else "",
        cwd=cwd,
        cwd_original=cwd_original,
        created_at=conversation_first_timestamp(transcript)
        or (summary.last_modified if summary else None),
        updated_at=summary.last_modified if summary else None,
        steps=steps,
        provenance=provenance,
    )
    stats = {
        "read": read_stats,
        "link": link_stats,
        "messages": message_stats,
        "transcript_records": len(transcript),
        "cwd_fallback": not cwd_exists,
        "summary_found": summary is not None,
        "task_logs": len(store.task_logs(root, conversation_id)),
    }
    if own_workdir:
        # The snapshot lives in a temp dir. Keep it until the process ends.
        conversation._tempdir = tmp  # type: ignore[attr-defined]
    # Keep the transcript for independent content validation (not part of the IR).
    conversation._transcript = transcript  # type: ignore[attr-defined]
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
