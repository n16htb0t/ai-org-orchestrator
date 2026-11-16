"""Department + agent registry, loaded from TOML configuration."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from ..core.errors import ConfigError

PKG_CONFIG = Path(__file__).resolve().parent.parent / "config"


@dataclass(frozen=True)
class Agent:
    id: str
    title: str
    department: str
    role: str              # lead | specialist
    focus: str = ""
    name: str = ""         # friendly first name, unique across the organization
    skills: tuple = ()     # skill names assigned to this agent

    @property
    def display(self) -> str:
        """e.g. 'Maya · Backend Architect' — what humans see in logs, UI, commits."""
        return f"{self.name} · {self.title}" if self.name else self.title


@dataclass
class Department:
    id: str
    name: str
    lead: Agent
    specialists: list[Agent]
    write: list[str]
    exclude: list[str] = field(default_factory=list)
    tier: str = "standard"
    budget_usd: float = 20.0
    min_risk: str = "low"
    tools: list[str] = field(default_factory=list)
    gate_role: str | None = None
    bash_extra: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    raw: dict = field(default_factory=dict)     # original config (for org-design rewrites)

    @property
    def agents(self) -> list[Agent]:
        return [self.lead, *self.specialists]


class Registry:
    def __init__(self, departments: list[Department], name_overrides: dict[str, str] | None = None):
        from dataclasses import replace
        from .names import assign_names
        ids = [a.id for d in departments for a in d.agents]
        names = assign_names(ids, {k: v for k, v in (name_overrides or {}).items() if k in ids})
        for d in departments:
            d.lead = replace(d.lead, name=names[d.lead.id])
            d.specialists = [replace(a, name=names[a.id]) for a in d.specialists]
        self.departments = {d.id: d for d in departments}
        self.agents: dict[str, Agent] = {}
        for d in departments:
            for a in d.agents:
                if a.id in self.agents:
                    raise ConfigError(f"duplicate agent id {a.id}")
                self.agents[a.id] = a

    @classmethod
    def load(cls, path: str | Path | None = None, src: str | None = None,
             names: dict[str, str] | None = None, layout=None) -> "Registry":
        """Globs may use {src} {org} {spec} {cfg} (see core/layout.py). `src` alone = legacy layout tokens."""
        from ..core.layout import Layout
        layout = layout or (Layout.legacy(src) if src else Layout())
        path = Path(path) if path else PKG_CONFIG / "departments.toml"
        data = tomllib.loads(path.read_text())
        depts = []
        overrides: dict[str, str] = {}
        for raw in data.get("department", []):
            if raw.get("enabled", True) is False:
                continue                         # project-specific org design can switch departments off
            for a in [raw.get("lead", {}), *raw.get("specialists", [])]:
                if a.get("name"):
                    overrides[a["id"]] = a["name"]
            try:
                did = raw["id"]
                lead = Agent(raw["lead"]["id"], raw["lead"]["title"], did, "lead", raw["lead"].get("focus", ""),
                             skills=tuple(raw["lead"].get("skills", [])))
                specs = [Agent(s["id"], s["title"], did, "specialist", s.get("focus", ""), skills=tuple(s.get("skills", [])))
                         for s in raw.get("specialists", [])]
                expand = lambda globs: [layout.expand(g) for g in globs]  # noqa: E731
                depts.append(Department(
                    id=did, name=raw["name"], lead=lead, specialists=specs,
                    write=expand(raw.get("write", [])), exclude=expand(raw.get("exclude", [])),
                    tier=raw.get("tier", "standard"), budget_usd=float(raw.get("budget_usd", 20)),
                    min_risk=raw.get("min_risk", "low"), tools=raw.get("tools", ["Read", "Glob", "Grep"]),
                    gate_role=raw.get("gate_role"), bash_extra=raw.get("bash_extra", []),
                    skills=raw.get("skills", []), raw=raw,
                ))
            except KeyError as e:
                raise ConfigError(f"department config missing {e}: {raw.get('id')}") from e
        return cls(depts, {**(names or {}), **overrides})   # explicit config names win over remembered ones

    def dept(self, did: str) -> Department:
        if did not in self.departments:
            raise ConfigError(f"unknown department {did!r}")
        return self.departments[did]

    def display(self, agent_id: str | None) -> str:
        a = self.agents.get(agent_id or "")
        return a.display if a else (agent_id or "-")

    def gate_department(self, role: str) -> Department:
        for d in self.departments.values():
            if d.gate_role == role:
                return d
        raise ConfigError(f"no department registered for gate {role!r}")

    def pick_agent(self, department: str, hint: str | None, text: str = "") -> Agent:
        """Choose the specialist: explicit hint, else best keyword overlap with title/focus, else the lead."""
        d = self.dept(department)
        if hint and hint in self.agents and self.agents[hint].department == department:
            return self.agents[hint]
        words = {w for w in text.lower().replace("/", " ").replace("-", " ").split() if len(w) > 3}
        best, score = None, 0
        for a in d.specialists:
            vocab = set((a.title + " " + a.focus).lower().replace("/", " ").replace("-", " ").split())
            s = len(words & vocab)
            if s > score:
                best, score = a, s
        return best or (d.specialists[0] if d.specialists else d.lead)
