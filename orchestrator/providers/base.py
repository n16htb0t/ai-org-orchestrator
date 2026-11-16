"""LLM provider interface. Providers execute an agent inside a working directory and return structured output."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import threading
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


LEGACY = ("claude-cli", "anthropic-api", "mock")


def get_provider(name: str, cfg: dict | None = None) -> Provider:
    """Build a provider. `name` is a legacy provider name (claude-cli | anthropic-api | mock) or, with `cfg`
    (a `[providers.<name>]` table), any registered name whose `type` selects the implementation:
    claude-cli | anthropic-api | mock | openai-compat | agent-cli."""
    kind = (cfg or {}).get("type", name)
    opts = {k: v for k, v in (cfg or {}).items() if k not in ("type", "tiers", "enabled")}
    if kind == "claude-cli":
        from .claude_cli import ClaudeCLIProvider
        return ClaudeCLIProvider(opts.get("binary"))
    if kind == "anthropic-api":
        from .anthropic_api import AnthropicAPIProvider
        return AnthropicAPIProvider()
    if kind == "mock":
        from .mock import MockProvider
        return MockProvider()
    if kind == "openai-compat":
        from .openai_compat import OpenAICompatProvider
        return OpenAICompatProvider(label=name, **opts)
    if kind == "agent-cli":
        from .agent_cli import AgentCLIProvider
        return AgentCLIProvider(label=name, **opts)
    raise ValueError(f"unknown provider {name}" + (f" (type {kind})" if cfg else ""))


class ProviderPool:
    """Named provider instances, built lazily from policy `[providers.<name>]` (or legacy names) and cached so
    parallel calls share one instance per provider. `fixed` (an explicit instance, e.g. a test's MockProvider)
    is returned for every name: the orchestrator then never fails over."""

    def __init__(self, policy: dict, fixed: Provider | None = None):
        self.cfg: dict = {k: v for k, v in (policy.get("providers") or {}).items() if isinstance(v, dict)}
        self.fixed = fixed
        self.cache: dict[str, Provider] = {}
        self.extra: dict[str, Provider] = {}
        self._lock = threading.Lock()

    def register(self, name: str, provider: Provider) -> None:
        """Register a ready-made instance under `name` (takes precedence over config)."""
        self.extra[name] = provider

    def get(self, name: str) -> Provider:
        if self.fixed is not None:
            return self.fixed
        if name in self.extra:
            return self.extra[name]
        with self._lock:
            if name not in self.cache:
                self.cache[name] = get_provider(name, self.cfg.get(name))
            return self.cache[name]
