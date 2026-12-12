"""Portable intermediate representation of an Antigravity conversation.

Readers (DB, transcript, ACP) produce `Step` values. The Pi writer consumes them.
Nothing here is Pi-specific and nothing is invented: a field is `None` when the
source did not record it.
"""

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Usage:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0

    @property
    def total(self) -> int:
        return self.input + self.output + self.cache_read + self.cache_write

    def as_pi_usage(self) -> dict[str, Any]:
        return {
            "input": self.input,
            "output": self.output,
            "cacheRead": self.cache_read,
            "cacheWrite": self.cache_write,
            "totalTokens": self.total,
            # Antigravity is subscription-billed. Imported history carries no real prices.
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
        }


@dataclass
class ImageRef:
    path: str
    mime_type: str


@dataclass
class Call:
    id: str
    name: str
    arguments: dict[str, Any]
    signature: bytes | None = None
    synthetic: bool = False
    recovered: bool = False


@dataclass
class Step:
    """One Antigravity step, normalized.

    `kind` is one of: user, planner, tool_result, system, notice, checkpoint, unknown.
    """

    idx: int
    kind: str
    status: int = 0
    created_at: str | None = None
    text: str | None = None
    thinking: str | None = None
    calls: list[Call] = field(default_factory=list)
    result_call_id: str | None = None
    result_call_name: str | None = None
    output_path: str | None = None
    output_bytes: int | None = None
    file_edits: list[dict] = field(default_factory=list)
    is_error: bool = False
    images: list[ImageRef] = field(default_factory=list)
    model: str | None = None
    usage: Usage | None = None
    summary: str | None = None
    summary_source: str | None = None
    wrapper: str | None = None
    tokens_before: int | None = None
    tokens_before_source: str | None = None
    notice_detail: str | None = None
    notice_code: int | None = None
    artifacts: list[dict] = field(default_factory=list)
    message_id: str | None = None
    error_message: str | None = None
    transcript_errors: list[str] = field(default_factory=list)
    raw_type: int | None = None


@dataclass
class Conversation:
    id: str
    title: str
    cwd: str
    cwd_original: str | None
    created_at: str | None
    updated_at: str | None
    steps: list[Step]
    provenance: dict = field(default_factory=dict)

    def steps_of(self, kind: str) -> list[Step]:
        return [step for step in self.steps if step.kind == kind]


@dataclass
class Counters:
    """Drop/fidelity accounting reported in the manifest."""

    drops: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    conversions: dict[str, int] = field(default_factory=dict)

    def drop(self, reason: str, count: int = 1) -> None:
        self.drops[reason] = self.drops.get(reason, 0) + count

    def convert(self, what: str, count: int = 1) -> None:
        self.conversions[what] = self.conversions.get(what, 0) + count

    def note(self, message: str) -> None:
        self.notes.append(message)

    def as_dict(self) -> dict[str, Any]:
        return {
            "conversions": dict(sorted(self.conversions.items())),
            "drops": dict(sorted(self.drops.items())),
            "notes": list(self.notes),
        }
