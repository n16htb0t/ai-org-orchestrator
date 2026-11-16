"""Per-project organization design. After discovery, an Org Designer agent reads the project spec and proposes how
to staff THIS project: switch off departments it doesn't need, add specialists (or whole departments) it does, and
suggest skills. The proposal is a governance change, so it waits for the human; on approval the project's
<cfg>/departments.toml (.ai-org/config/, legacy orchestration/) is rewritten and committed (main + integration)."""
from __future__ import annotations

import json
import re
import tomllib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..core.engine import Orchestrator

SCHEMA = {"type": "object", "properties": {
    "summary": {"type": "string"},
    "disable": {"type": "array", "items": {"type": "object", "properties": {
        "department": {"type": "string"}, "reason": {"type": "string"}}, "required": ["department", "reason"]}},
    "add_specialists": {"type": "array", "items": {"type": "object", "properties": {
        "department": {"type": "string"}, "id": {"type": "string"}, "title": {"type": "string"},
        "focus": {"type": "string"}}, "required": ["department", "id", "title", "focus"]}},
    "add_departments": {"type": "array", "items": {"type": "object", "properties": {
        "id": {"type": "string"}, "name": {"type": "string"}, "lead_title": {"type": "string"},
        "specialists": {"type": "array", "items": {"type": "object", "properties": {
            "id": {"type": "string"}, "title": {"type": "string"}, "focus": {"type": "string"}},
            "required": ["id", "title"]}},
        "write": {"type": "array", "items": {"type": "string"}},
        "tier": {"type": "string", "enum": ["cheap", "standard", "strong"]},
        "reason": {"type": "string"}}, "required": ["id", "name", "lead_title", "specialists", "write", "reason"]}},
    "rescope": {"type": "array", "description": "fit departments' write globs to this project's folder layout",
                "items": {"type": "object", "properties": {"department": {"type": "string"},
                                                           "write": {"type": "array", "items": {"type": "string"}}},
                          "required": ["department", "write"]}},
    "skills": {"type": "array", "items": {"type": "object", "properties": {
        "department": {"type": "string"}, "name": {"type": "string"}, "why": {"type": "string"}},
        "required": ["department", "name", "why"]}}},
    "required": ["summary", "disable", "add_specialists", "add_departments"]}

PROMPT = """You are the Org Designer. Staff this AI organization for THIS project only.
Read {spec}PROJECT_VISION.md, {spec}PROJECT_REQUIREMENTS.md, {spec}PROJECT_ARCHITECTURE.md and {spec}PROJECT_ROADMAP.md.
Current organization (department: specialists):
{roster}
Rules: fewer agents = fewer tokens and faster delivery. Disable departments the project clearly does not need
(never: project-management, product, qa, reviewer, security). Add specialists only for recurring, project-specific
expertise (e.g. a Telegram/Telethon collector specialist); add a department only for a large area no department
owns, with write globs under {src}/ that don't overlap existing owners. Ids are kebab-case and unique.
If the project's code layout (from {spec}PROJECT_ARCHITECTURE.md) differs from the departments' write globs, `rescope`
them so every source folder has exactly one owning department (globs under {src}/; keep {org}departments/<id>/** entries).
Suggest skills (reusable instruction packs) the human could install. Do not modify files. Return the structured result."""


def _q(v) -> str:
    return json.dumps(v, ensure_ascii=False)


def to_toml(departments: list[dict]) -> str:
    out = ["# Department registry for this project (designed per project; edit freely, then restart `orch`).",
           "# Tokens: {src} = policy project.source_root, {org} = org_root + '/', {spec} = spec folder, {cfg} = config",
           "# folder (see orchestrator/core/layout.py). Set enabled = false to switch a department off.", ""]
    for d in departments:
        out.append("[[department]]")
        for k in ("id", "name", "enabled", "gate_role", "tier", "budget_usd", "min_risk"):
            if k in d:
                out.append(f"{k} = {_q(d[k]) if not isinstance(d[k], bool) else str(d[k]).lower()}")
        lead = d["lead"]
        out.append("lead = { " + ", ".join(f"{k} = {_q(v)}" for k, v in lead.items()) + " }")
        out.append("specialists = [")
        for s in d.get("specialists", []):
            out.append("  { " + ", ".join(f"{k} = {_q(v)}" for k, v in s.items()) + " },")
        out.append("]")
        for k in ("write", "exclude", "tools", "bash_extra", "skills"):
            if d.get(k):
                out.append(f"{k} = {_q(d[k])}")
        out.append("")
    return "\n".join(out)


class OrgDesigner:
    def __init__(self, orch: "Orchestrator"):
        self.o = orch
        self.path = orch.repo / orch.layout.cfg("departments.toml")

    def propose(self):
        o = self.o
        pm = o.registry.dept("project-management")
        holder = o.create_task(title="Org design for this project", department="project-management", kind="plan",
                               agent=pm.lead.id, stage="discovery", risk="low", complexity=3, priority=0, milestone="M0")
        if holder is None:
            return None
        o.store.set_status(holder, "in_progress")
        wt = o.git.worktree(f"{holder.id}-org", f"orch/read/{holder.id}")
        o.git.run("reset", "-q", "--hard", o.git.int_ref, "--", cwd=wt)
        org = "\n".join(f"- {d.id}: {', '.join(a.id for a in d.specialists)}" for d in o.registry.departments.values())
        res = o.call_agent(holder, pm.lead, pm, "plan",
                           o.layout.expand(PROMPT).format(roster=org), SCHEMA, wt,
                           tools=["Read", "Glob", "Grep"])
        o.git.remove_worktree(f"{holder.id}-org")
        if not res.ok:
            o.store.set_status(holder, "failed", reason=res.error)
            return None
        o.store.kv_set("org_proposal", json.dumps(res.output))
        o.store.set_status(holder, "completed")
        return o.store.request_approval("org", "departments.toml", self.describe(res.output))

    @staticmethod
    def describe(p: dict) -> str:
        parts = [p.get("summary", "")]
        if p.get("disable"):
            parts.append("Disable: " + "; ".join(f"{x['department']} ({x['reason']})" for x in p["disable"]))
        if p.get("add_specialists"):
            parts.append("Add specialists: " + "; ".join(f"{x['title']} → {x['department']}" for x in p["add_specialists"]))
        if p.get("add_departments"):
            parts.append("Add departments: " + "; ".join(f"{x['name']} ({x['reason']})" for x in p["add_departments"]))
        if p.get("rescope"):
            parts.append("Re-scope: " + "; ".join(f"{x['department']} → {', '.join(x['write'][:3])}" for x in p["rescope"]))
        if p.get("skills"):
            parts.append("Suggested skills: " + "; ".join(f"{x['name']} for {x['department']}" for x in p["skills"]))
        return " | ".join(x for x in parts if x)[:3000]

    def apply(self, proposal: dict | None = None) -> str:
        """Apply an approved proposal to <cfg>/departments.toml (main + integration)."""
        p = proposal or json.loads(self.o.store.kv_get("org_proposal") or "{}")
        depts = tomllib.loads(self.path.read_text())["department"]
        by = {d["id"]: d for d in depts}
        protected = {"project-management", "product", "qa", "reviewer", "security"}
        L = self.o.layout
        own = ("departments/", "{org}departments/", L.org("departments/"))
        banned = tuple(dict.fromkeys((".github", "orchestration", "{cfg}", L.cfg(), "{org}vision-board", L.org("vision-board"),
                                      "vision-board", "{org}tasks/", L.org("tasks/"), "tasks/")))
        for x in p.get("disable", []):
            if x["department"] in by and x["department"] not in protected:
                by[x["department"]]["enabled"] = False
        for x in p.get("rescope", []):
            d = by.get(x["department"])
            if d and x.get("write"):
                keep = [g for g in d.get("write", []) if g.startswith(own)]
                d["write"] = [g for g in x["write"] if not g.startswith(banned)] + keep
        ids = {a["id"] for d in depts for a in [d["lead"], *d.get("specialists", [])]}
        slug = lambda s: re.sub(r"[^a-z0-9-]+", "-", s.lower()).strip("-")[:40]  # noqa: E731
        for x in p.get("add_specialists", []):
            d, aid = by.get(x["department"]), slug(x["id"])
            if d and aid not in ids:
                d.setdefault("specialists", []).append({"id": aid, "title": x["title"], "focus": x.get("focus", "")})
                ids.add(aid)
        for x in p.get("add_departments", []):
            did = slug(x["id"])
            if did in by:
                continue
            specs = [{"id": slug(s["id"]), "title": s["title"], "focus": s.get("focus", "")}
                     for s in x.get("specialists", []) if slug(s["id"]) not in ids]
            ids.update(s["id"] for s in specs)
            new = {"id": did, "name": x["name"], "tier": x.get("tier", "standard"), "budget_usd": 20, "min_risk": "medium",
                   "lead": {"id": f"{did}-lead", "title": x["lead_title"]}, "specialists": specs,
                   "write": [g for g in x.get("write", []) if not g.startswith(banned)] + [f"{{org}}departments/{did}/**"],
                   "tools": ["Read", "Write", "Edit", "Glob", "Grep", "Bash"]}
            depts.append(new)
            by[did] = new
        text = to_toml(depts)
        tomllib.loads(text)  # validate
        self.path.write_text(text)
        msg = "chore(org): apply approved project-specific org design"
        self.o.git.run("add", str(self.path.relative_to(self.o.repo)))
        if self.o.git.run("diff", "--cached", "--name-only"):
            self.o.git.run("commit", "-q", "-m", msg)
        self.o.git.commit_system_files({L.cfg("departments.toml"): text}, msg)
        self.o.store.event("org_design_applied", None, "human", summary=self.describe(p)[:500])
        return text
