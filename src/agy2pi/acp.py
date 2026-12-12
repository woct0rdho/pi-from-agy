"""Optional ACP cross-check: replay a conversation through `agy acp` and compare shape.

`session/load` streams the whole history as `session/update` notifications. It carries
no thought signatures and no step boundaries, but its counts must line up with the
database-derived events, which makes it a cheap drift detector for store changes.
"""

import json
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field


@dataclass
class AcpReplay:
    ok: bool
    error: str | None = None
    kinds: dict = field(default_factory=dict)
    total: int = 0


class _AcpClient:
    def __init__(self, binary: str, cwd: str, timeout: float):
        self.timeout = timeout
        self.process = subprocess.Popen(
            [binary, "acp", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=cwd,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        self.next_id = 0
        self.responses: dict[int, dict] = {}
        self.notifications: list[dict] = []
        self.lock = threading.Lock()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            with self.lock:
                if "id" in message and ("result" in message or "error" in message):
                    self.responses[message["id"]] = message
                else:
                    self.notifications.append(message)

    def request(self, method: str, params: dict) -> dict:
        with self.lock:
            self.next_id += 1
            request_id = self.next_id
        assert self.process.stdin is not None
        self.process.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}) + "\n"
        )
        self.process.stdin.flush()
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            with self.lock:
                if request_id in self.responses:
                    return self.responses.pop(request_id)
            time.sleep(0.05)
        return {"error": {"message": "timeout"}}

    def close(self) -> None:
        try:
            if self.process.stdin:
                self.process.stdin.close()
        except OSError:
            pass
        self.process.terminate()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()


def replay(conversation_id: str, cwd: str, binary: str | None = None, settle: float = 2.0,
           timeout: float = 30.0) -> AcpReplay:
    binary = binary or shutil.which("agy") or "agy"
    if shutil.which(binary) is None:
        return AcpReplay(ok=False, error=f"`{binary}` not found on PATH")
    client = _AcpClient(binary, cwd, timeout)
    try:
        init = client.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": True, "writeTextFile": True}},
                "clientInfo": {"name": "agy2pi", "version": "0.1.0"},
            },
        )
        if "error" in init:
            return AcpReplay(ok=False, error=f"initialize failed: {init['error']}")
        loaded = client.request("session/load", {"sessionId": conversation_id, "cwd": cwd, "mcpServers": []})
        if "error" in loaded:
            return AcpReplay(ok=False, error=f"session/load failed: {loaded['error']}")
        time.sleep(settle)
        with client.lock:
            notifications = list(client.notifications)
    finally:
        client.close()

    kinds: dict[str, int] = {}
    for notification in notifications:
        update = (notification.get("params") or {}).get("update") or {}
        kind = update.get("sessionUpdate")
        if kind:
            kinds[kind] = kinds.get(kind, 0) + 1
    return AcpReplay(ok=True, kinds=kinds, total=sum(kinds.values()))


def compare(replay_result: AcpReplay, conversation) -> tuple[list[str], list[str]]:
    """Compare ACP replay counts with the database-derived conversation.

    Returns (problems, observations). ACP's `session/load` replay is authoritative only
    for sessions without compaction: for a compacted conversation it replays a bounded,
    model-facing subset (fewer thoughts and tool calls than the stored history), so the
    counts are reported as observations instead of failing the conversion.
    """
    if not replay_result.ok:
        return [f"ACP replay unavailable: {replay_result.error}"], []
    kinds = replay_result.kinds
    user_steps = sum(1 for step in conversation.steps if step.kind == "user")
    planner = [step for step in conversation.steps if step.kind == "planner"]
    thinking = sum(1 for step in planner if (step.thinking or "").strip())
    tool_calls = sum(len(step.calls) for step in planner)
    plain_text = sum(1 for step in planner if (step.text or "").strip())
    checks = (
        ("user_message_chunk", user_steps, "user turns"),
        ("agent_thought_chunk", thinking, "thinking blocks"),
        ("tool_call", tool_calls, "tool calls"),
        ("agent_message_chunk", plain_text, "assistant text turns"),
    )
    compacted = any(step.kind == "checkpoint" for step in conversation.steps)
    bucket: list[str] = []
    for kind, expected, label in checks:
        actual = kinds.get(kind, 0)
        if actual != expected:
            bucket.append(f"ACP {kind}={actual} but source {label}={expected}")
    if not bucket:
        return [], []
    if compacted:
        return [], bucket
    return bucket, []


def compare_problems(replay_result: AcpReplay, conversation) -> list[str]:
    problems, _observations = compare(replay_result, conversation)
    return problems


def compare_observations(replay_result: AcpReplay, conversation) -> list[str]:
    _problems, observations = compare(replay_result, conversation)
    return observations
