"""Organization memory. Three sources:
  - agents: `learnings` in their structured output (facts, conventions, gotchas worth remembering)
  - gates: every rejection becomes a lesson for the owning department (what reviewers/QA keep flagging)
  - humans: `orch memory add` / dashboard
Retrieval is cheap and local: token overlap with the task, department-scoped + global, top-k into the prompt.
Mirrored to departments/<id>/LESSONS.md and shared/knowledge-base/MEMORY.md by the board sync."""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..context.context import tokenize

if TYPE_CHECKING:
    from ..core.engine import Orchestrator
    from ..core.models import Task


class Memory:
    def __init__(self, orch: "Orchestrator"):
        self.o = orch

    def relevant(self, task: "Task", k: int = 6) -> list[dict]:
        rows = self.o.store.q("SELECT * FROM memory WHERE active=1 AND (department IS NULL OR department=?) "
                              "ORDER BY ts DESC LIMIT 400", (task.department,))
        if not rows:
            return []
        q = tokenize(f"{task.title} {task.description} {' '.join(task.acceptance)}")
        scored = []
        for r in rows:
            toks = tokenize(r["text"] + " " + (r["tags"] or ""))
            s = len(q & toks) / (1 + len(toks) ** 0.5)
            s += 0.4 if r["source"] == "human" else 0.0          # owner's word weighs most
            s += 0.2 if r["department"] == task.department else 0.0
            s += 0.15 if r["kind"] == "lesson" else 0.0
            scored.append((s, r))
        scored.sort(key=lambda x: -x[0])
        picked = [r for s, r in scored[:k] if s > 0.05]
        for r in picked:
            self.o.store.x("UPDATE memory SET uses=uses+1 WHERE id=?", (r["id"],))
        return picked

    def render(self, task: "Task") -> str:
        rows = self.relevant(task)
        if not rows:
            return ""
        lines = [f"- ({r['kind']}, {'owner' if r['source'] == 'human' else r['source']}) {r['text']}" for r in rows]
        return "## Team memory (lessons and facts from earlier work — follow them)\n" + "\n".join(lines)

    def learn_from_rejection(self, task: "Task", gate: str, issues: list[dict]) -> None:
        for i in issues[:3]:
            if i.get("severity") in ("P0", "P1", "P2"):
                self.o.store.add_memory(task.department, f"{gate} flagged: {i.get('title', '')} — {str(i.get('detail', ''))[:200]}",
                                        "gate", "lesson", task.id, tags=gate)

    def learn_from_output(self, task: "Task", learnings: list) -> None:
        for l in (learnings or [])[:5]:
            text = l if isinstance(l, str) else l.get("text", "")
            scope = None if (isinstance(l, dict) and l.get("scope") == "project") else task.department
            self.o.store.add_memory(scope, text, "agent", "fact", task.id)

    def files(self) -> dict[str, str]:
        rows = self.o.store.q("SELECT * FROM memory WHERE active=1 ORDER BY ts")
        out: dict[str, str] = {}
        glob_rows = [r for r in rows if not r["department"]]
        org = self.o.layout.org
        out[org("shared/knowledge-base/MEMORY.md")] = ("# Project memory\n\nShared facts and owner guidance. Maintained by the "
                                                  "orchestrator.\n\n" + "\n".join(f"- [{r['source']}] {r['text']}" for r in glob_rows) + "\n")
        for d in self.o.registry.departments:
            dr = [r for r in rows if r["department"] == d]
            if dr:
                out[org(f"departments/{d}/LESSONS.md")] = (f"# Lessons — {self.o.registry.dept(d).name}\n\nInjected into this "
                                                       "department's prompts when relevant.\n\n" +
                                                       "\n".join(f"- [{r['source']}/{r['kind']}] {r['text']} (used {r['uses']}x)" for r in dr) + "\n")
        return out
