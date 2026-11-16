"""Deterministic provider for tests and dry runs. Behaviour is scripted per (purpose, agent/department)."""
from __future__ import annotations

from typing import Callable

from ..core.models import AgentResult
from .base import AgentCall, Provider

Handler = Callable[[AgentCall], dict | AgentResult]


class MockProvider(Provider):
    name = "mock"

    def __init__(self):
        self.handlers: list[tuple[Callable[[AgentCall], bool], Handler]] = []
        self.calls: list[AgentCall] = []

    def on(self, predicate: Callable[[AgentCall], bool], handler: Handler) -> "MockProvider":
        self.handlers.insert(0, (predicate, handler))
        return self

    def run(self, call: AgentCall) -> AgentResult:
        self.calls.append(call)
        for pred, handler in self.handlers:
            if pred(call):
                out = handler(call)
                if isinstance(out, AgentResult):
                    return out
                return AgentResult(True, out, model=call.model, input_tokens=1000, output_tokens=200, cost_usd=0.01)
        return AgentResult(True, self.default(call), model=call.model, input_tokens=500, output_tokens=100, cost_usd=0.005)

    @staticmethod
    def default(call: AgentCall) -> dict:
        if call.purpose == "gate_qa":
            return {"decision": "PASS", "summary": "mock qa pass", "issues": [], "tests_run": ["mock"]}
        if call.purpose == "resolve_conflict":
            return {"status": "resolved", "summary": "mock resolve"}
        if call.purpose in ("gate_review", "gate_security", "gate_qa_review", "gate_supervisor"):
            return {"decision": "APPROVED", "summary": "mock approve", "issues": []}
        if call.purpose == "decompose":
            return {"summary": "no split", "subtasks": [], "requests": []}
        if call.purpose == "plan":
            return {"summary": "empty plan", "milestones": []}
        return {"status": "done", "summary": "mock work", "files_changed": [], "tests_run": [], "proposals": [],
                "requests": [], "blockers": []}
