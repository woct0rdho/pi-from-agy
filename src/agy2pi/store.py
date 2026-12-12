"""Read-only access to the Antigravity CLI store on this machine.

Nothing here writes to `~/.gemini`: the SQLite databases are copied through the
backup API into a private temp directory before being read, so a live CLI holding
the original open cannot be disturbed (or disturbed by us).
"""

import json
import os
import sqlite3
import tempfile
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

DEFAULT_APP_DIR = Path(".gemini") / "antigravity-cli"
SUMMARY_DB = "conversation_summaries.db"


def store_root(explicit: str | None = None) -> Path:
    if explicit:
        root = Path(explicit).expanduser()
    elif os.environ.get("AGY_STORE"):
        root = Path(os.environ["AGY_STORE"]).expanduser()
    else:
        root = Path.home() / DEFAULT_APP_DIR
    if not root.is_dir():
        raise FileNotFoundError(f"Antigravity CLI store not found: {root}")
    return root.resolve()


def uri_to_path(uri: str) -> str:
    """Turn a store URI (`file:///home/...`, `file:///C:/...`) into a local path.

    Antigravity writes `file://` URIs on every platform. A naive `file:///` strip
    drops the leading slash on POSIX and makes every media file look relative.
    Plain (already filesystem) paths are returned unchanged.
    """
    if not uri or not uri.lower().startswith("file:"):
        return uri
    parsed = urllib.parse.urlparse(uri)
    path = urllib.parse.unquote(parsed.path)
    if parsed.netloc and parsed.netloc.lower() not in ("", "localhost"):
        # UNC share: file://server/share/path
        path = f"//{parsed.netloc}{path}"
    if os.name == "nt":
        # Windows drive letters arrive as /C:/path . UNC paths keep the doubled prefix.
        if len(path) >= 3 and path[0] == "/" and path[2] == ":":
            path = path[1:]
        path = path.replace("/", "\\")
    return path


@dataclass
class Summary:
    conversation_id: str
    title: str
    preview: str
    step_count: int
    last_modified: str | None
    workspace_uris: list[str]
    status: str
    killed: bool
    last_user_input_step_index: int
    parent_conversation_id: str | None = None
    nesting_depth: int = 0
    agent_name: str = ""
    project_id: str = ""
    app_data_dir: str = ""
    source: str = ""
    last_user_input_time: str | None = None

    @property
    def cwd(self) -> tuple[str, str | None]:
        """Return (cwd, original URI) for the first workspace recorded by the store."""
        for uri in self.workspace_uris:
            return uri_to_path(uri), uri
        return str(Path.home()), None


def _connect_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)


def snapshot_sqlite(path: Path, workdir: Path) -> Path:
    """Copy a live SQLite database consistently (backup API), returning the copy.

    The backup API reads through any WAL, so the copy is self-contained. Copying the
    source `-wal`/`-shm` sidecars afterwards would attach unrelated frames to the
    snapshot and was the reason a few conversions were flaky on Windows.
    """
    target = workdir / f"{path.stem}.snapshot.db"
    source = _connect_ro(path)
    try:
        dest = sqlite3.connect(target.as_posix())
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()
    return target


def read_summaries(root: Path) -> dict[str, Summary]:
    db = root / SUMMARY_DB
    if not db.exists():
        return {}
    con = _connect_ro(db)
    try:
        available = {row[1] for row in con.execute("pragma table_info(conversation_summaries)")}
        wanted = [
            "conversation_id",
            "title",
            "preview",
            "step_count",
            "last_modified_time",
            "workspace_uris",
            "status",
            "killed",
            "last_user_input_step_index",
            "parent_conversation_id",
            "nesting_depth",
            "agent_name",
            "project_id",
            "app_data_dir",
            "source",
            "last_user_input_time",
        ]
        columns = [column for column in wanted if column in available]
        cursor = con.execute(f"select {', '.join(columns)} from conversation_summaries")
        names = [description[0] for description in cursor.description]
        rows = [dict(zip(names, row)) for row in cursor.fetchall()]
    finally:
        con.close()
    out: dict[str, Summary] = {}
    for row in rows:
        cid = row["conversation_id"]
        try:
            parsed = json.loads(row.get("workspace_uris") or "[]")
        except json.JSONDecodeError:
            parsed = []
        out[cid] = Summary(
            conversation_id=cid,
            title=row.get("title") or "",
            preview=row.get("preview") or "",
            step_count=int(row.get("step_count") or 0),
            last_modified=row.get("last_modified_time"),
            workspace_uris=[u for u in parsed if isinstance(u, str)],
            status=row.get("status") or "",
            killed=bool(row.get("killed")),
            last_user_input_step_index=int(
                row.get("last_user_input_step_index")
                if row.get("last_user_input_step_index") is not None
                else -1
            ),
            parent_conversation_id=row.get("parent_conversation_id") or None,
            nesting_depth=int(row.get("nesting_depth") or 0),
            agent_name=row.get("agent_name") or "",
            project_id=row.get("project_id") or "",
            app_data_dir=row.get("app_data_dir") or "",
            source=row.get("source") or "",
            last_user_input_time=row.get("last_user_input_time"),
        )
    return out


def conversation_dbs(root: Path) -> list[Path]:
    folder = root / "conversations"
    if not folder.is_dir():
        return []
    return sorted(folder.glob("*.db"))


def brain_dir(root: Path, conversation_id: str) -> Path:
    return root / "brain" / conversation_id / ".system_generated"


def transcript_paths(root: Path, conversation_id: str) -> tuple[Path, Path]:
    base = brain_dir(root, conversation_id) / "logs"
    return base / "transcript_full.jsonl", base / "transcript.jsonl"


def task_logs(root: Path, conversation_id: str) -> list[Path]:
    folder = brain_dir(root, conversation_id) / "tasks"
    if not folder.is_dir():
        return []
    return sorted(folder.glob("task-*.log"), key=lambda p: int(p.stem.split("-")[-1]) if p.stem.split("-")[-1].isdigit() else 0)


def step_output_files(root: Path, conversation_id: str) -> dict[int, Path]:
    """Full (untruncated) tool outputs, keyed by step index."""
    folder = brain_dir(root, conversation_id) / "steps"
    out: dict[int, Path] = {}
    if not folder.is_dir():
        return out
    for entry in folder.iterdir():
        if not entry.is_dir() or not entry.name.isdigit():
            continue
        output = entry / "output.txt"
        if output.exists():
            out[int(entry.name)] = output
    return out


def temp_workdir() -> tempfile.TemporaryDirectory:
    return tempfile.TemporaryDirectory(prefix="agy2pi-")
