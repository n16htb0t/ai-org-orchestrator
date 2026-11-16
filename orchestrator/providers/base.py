"""LLM provider interface. Providers execute an agent inside a working directory and return structured output."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from ..core.models import AgentResult


@dataclass
class AgentCall:
    agent_id: str
    department: str
    system_prompt: str
    prompt: str
    cwd: Path
    model: str
    fallback_model: str | None
    schema: dict
    tools: list[str]
    bash_allow: list[str] = field(default_factory=list)
    budget_usd: float = 2.0
    timeout_sec: int = 1800
    purpose: str = "work"
    task_id: str | None = None
    log_path: Path | None = None              # live transcript (JSONL) for the dashboard
    sandbox_rw: list[str] | None = None       # when set, run confined: only these paths writable
    on_start: object = None                   # callable(pid) so humans can stop a running agent


class Provider(ABC):
    name = "base"

    @abstractmethod
    def run(self, call: AgentCall) -> AgentResult: ...


def get_provider(name: str) -> Provider:
    if name == "claude-cli":
        from .claude_cli import ClaudeCLIProvider
        return ClaudeCLIProvider()
    if name == "anthropic-api":
        from .anthropic_api import AnthropicAPIProvider
        return AnthropicAPIProvider()
    if name == "mock":
        from .mock import MockProvider
        return MockProvider()
    raise ValueError(f"unknown provider {name}")
