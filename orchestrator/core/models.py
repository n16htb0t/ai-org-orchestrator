"""Core data types shared by every orchestration component."""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

STATUSES = (
    "backlog",      # created, dependencies not yet satisfied or not scheduled
    "assigned",     # ready for an agent
    "in_progress",  # an agent or gate is working on it
    "delegated",    # lead split it into subtasks; completes when children complete
    "blocked",      # waiting on a human, budget, or an external dependency
    "review",       # deliverable submitted, gates running
    "rejected",     # gate rejected; returns to owner (transient, becomes assigned)
    "completed",    # integrated into the integration branch
    "failed",       # attempts exhausted; escalated
    "cancelled",
)
TERMINAL = {"completed", "failed", "cancelled"}
RISKS = ("low", "medium", "high", "critical")
KINDS = ("work", "decompose", "discovery", "plan", "scout")
STAGES = (
    "discovery", "requirements", "research", "architecture", "design", "development",
    "qa", "integration", "review", "release", "monitoring", "maintenance",
)
SEVERITIES = ("P0", "P1", "P2", "P3", "P4")


def now() -> float:
    return time.time()


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def risk_max(*risks: str) -> str:
    return max(risks, key=RISKS.index)


@dataclass
class Task:
    id: str
    title: str
    department: str
    description: str = ""
    kind: str = "work"
    agent: str | None = None
    parent_id: str | None = None
    milestone: str | None = None
    stage: str = "development"
    status: str = "backlog"
    priority: int = 50            # lower runs first
    risk: str = "medium"
    complexity: int = 2           # 1..5
    acceptance: list[str] = field(default_factory=list)
    requirements: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    attempts: int = 0
    depth: int = 0
    branch: str | None = None
    feedback: list[str] = field(default_factory=list)
    result: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=now)
    updated_at: float = field(default_factory=now)

    JSON_FIELDS = ("acceptance", "requirements", "depends_on", "feedback", "result")

    def to_row(self) -> dict[str, Any]:
        row = asdict(self)
        for k in self.JSON_FIELDS:
            row[k] = json.dumps(row[k])
        return row

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "Task":
        data = dict(row)
        for k in cls.JSON_FIELDS:
            data[k] = json.loads(data[k]) if data.get(k) else ([] if k != "result" else {})
        return cls(**data)


@dataclass
class AgentResult:
    """Normalized output of one provider call."""
    ok: bool
    output: dict[str, Any]
    text: str = ""
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0
    duration_sec: float = 0.0
    error: str | None = None
    error_class: str | None = None   # transient | invalid_output | timeout | budget | fatal
