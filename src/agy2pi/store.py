"""Read-only access to the Antigravity CLI store on this machine.

Nothing here writes to `~/.gemini`: the SQLite databases are copied through the
backup API into a private temp directory before being read, so a live CLI holding
the original open cannot be disturbed (or disturbed by us).
"""

import json
import os
import shutil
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
    return root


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

    @property
    def cwd(self) -> tuple[str, str | None]:
        """Return (cwd, original) with a Windows-friendly path derived from the workspace URI."""
        for uri in self.workspace_uris:
            original = uri
            path = uri
            if path.startswith("file:///"):
                path = path[len("file:///"):]
            elif path.startswith("file://"):
                path = path[len("file://"):]
            path = urllib.parse.unquote(path)
            if os.name == "nt":
                path = path.replace("/", "\\")
                if len(path) >= 2 and path[1] == ":":
                    pass
            else:
                path = "/" + path.lstrip("/") if not path.startswith("/") else path
            return path, original
        return str(Path.home()), None


def _connect_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)


def snapshot_sqlite(path: Path, workdir: Path) -> Path:
    """Copy a live SQLite database consistently (backup API), returning the copy."""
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
    for suffix in ("-wal", "-shm"):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists():
            try:
                shutil.copy2(sidecar, target.with_name(target.name + suffix))
            except OSError:
                pass
    return target


def read_summaries(root: Path) -> dict[str, Summary]:
    db = root / SUMMARY_DB
    if not db.exists():
        return {}
    con = _connect_ro(db)
    try:
        rows = con.execute(
            "select conversation_id, title, preview, step_count, last_modified_time,"
            " workspace_uris, status, killed, last_user_input_step_index"
            " from conversation_summaries"
        ).fetchall()
    finally:
        con.close()
    out: dict[str, Summary] = {}
    for (cid, title, preview, step_count, modified, uris, status, killed, last_user_step) in rows:
        try:
            parsed = json.loads(uris) if uris else []
        except json.JSONDecodeError:
            parsed = []
        out[cid] = Summary(
            conversation_id=cid,
            title=title or "",
            preview=preview or "",
            step_count=int(step_count or 0),
            last_modified=modified,
            workspace_uris=[u for u in parsed if isinstance(u, str)],
            status=status or "",
            killed=bool(killed),
            last_user_input_step_index=int(last_user_step if last_user_step is not None else -1),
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
