"""Vision Board + repository mirrors. The orchestrator (not agents) writes these files onto the integration
branch so GitHub stays the source of truth for tasks, proposals, decisions, defects and traceability."""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

from ..core.models import STATUSES

if TYPE_CHECKING:
    from ..core.engine import Orchestrator


def _table(rows: list[dict], cols: list[str]) -> str:
    if not rows:
        return "_none_\n"
    out = "| " + " | ".join(cols) + " |\n|" + "---|" * len(cols) + "\n"
    for r in rows:
        out += "| " + " | ".join(str(r.get(c, "") or "").replace("|", "\\|").replace("\n", " ")[:160] for c in cols) + " |\n"
    return out


TASKS_NOTE = "Mirror of the orchestrator's task state. Written by the orchestrator only; do not edit by hand."


class Board:
    def __init__(self, orch: "Orchestrator"):
        self.o = orch

    def files(self) -> dict[str, str]:
        s = self.o.store
        tasks = s.tasks()
        files: dict[str, str] = {}
        index = [{"id": t.id, "title": t.title, "department": t.department, "agent": t.agent, "status": t.status,
                  "milestone": t.milestone, "stage": t.stage, "risk": t.risk, "parent": t.parent_id,
                  "depends_on": t.depends_on, "attempts": t.attempts, "requirements": t.requirements,
                  "summary": (t.result or {}).get("summary", "")[:300]} for t in tasks]
        org = self.o.layout.org
        files[org("tasks/INDEX.json")] = json.dumps(index, indent=1) + "\n"
        folder = {"backlog": "backlog", "assigned": "assigned", "in_progress": "in-progress", "delegated": "in-progress",
                  "blocked": "blocked", "review": "review", "rejected": "rejected", "completed": "completed",
                  "failed": "blocked", "cancelled": "rejected"}
        by_folder: dict[str, list[dict]] = {v: [] for v in folder.values()}
        for r in index:
            by_folder[folder[r["status"]]].append(r)
        for f, rows in by_folder.items():
            files[org(f"tasks/{f}/README.md")] = f"# Tasks: {f}\n\n{TASKS_NOTE}\n\n" + _table(rows, ["id", "department", "status", "milestone", "title"])

        props = s.q("SELECT * FROM proposals ORDER BY ts")
        files[org("vision-board/PROPOSALS.md")] = "# Proposals\n\nSubmitted by departments; the Project Manager decides.\n\n" + "".join(
            f"## {p['id']} — {p['title']}\n- Department: {p['department']} (task {p['task_id']})\n- Status: {p['status']}\n"
            f"- Problem: {p['problem']}\n- Recommendation: {p['recommendation']}\n- Evidence: {p['evidence']}\n"
            f"- Expected impact: {p['impact']}\n- Estimated cost: {p['cost']}\n- Risks: {p['risks']}\n"
            f"- Dependencies: {p['dependencies']}\n\n" for p in props if not p["title"].lower().startswith("open question"))
        files[org("vision-board/OPEN-QUESTIONS.md")] = "# Open questions\n\n" + "".join(
            f"- **{p['title']}** ({p['department']}): {p['problem']} — assumed default: {p['recommendation']} [{p['status']}]\n"
            for p in props if p["title"].lower().startswith("open question"))
        approvals = s.q("SELECT * FROM approvals ORDER BY ts")
        files[org("vision-board/DECISIONS.md")] = "# Decisions and approvals\n\n" + _table(
            approvals, ["id", "kind", "subject", "status", "decided_by", "note"])
        msgs = s.q("SELECT * FROM messages ORDER BY ts DESC LIMIT 200")
        files[org("vision-board/DISCUSSIONS.md")] = "# Inter-department messages (latest 200)\n\n" + _table(
            msgs, ["id", "from_dept", "to_dept", "kind", "task_id", "status", "body"])
        defects = s.q("SELECT * FROM defects ORDER BY ts")
        files[org("quality/defects/DEFECTS.md")] = "# Defect register\n\n" + _table(
            defects, ["id", "severity", "department", "task_id", "title", "requirement", "status", "verification"])
        trace = []
        for t in tasks:
            for req in t.requirements or ["-"]:
                gates = s.gate_records(t.id, t.attempts) if t.attempts else []
                trace.append({"requirement": req, "task": t.id, "title": t.title, "status": t.status,
                              "gates": ", ".join(f"{g['gate']}:{g['decision']}" for g in gates)})
        trace.sort(key=lambda r: r["requirement"])
        files[org("quality/traceability.md")] = "# Requirements traceability matrix\n\n" + _table(
            trace, ["requirement", "task", "title", "status", "gates"])
        files.update(self.department_files(tasks))
        files.update(self.o.memory.files())
        from ..dashboard.metrics import metrics
        m = metrics(self.o)
        files[org("tasks/STATUS.md")] = (f"# Orchestration status\n\n- Progress: {m['project']['progress_pct']}%\n"
                                    f"- Current stage: {m['project']['current_stage']}\n"
                                    f"- Active milestone: {m['project']['active_milestone']}\n"
                                    f"- Spend: ${m['cost']['total_usd']:.2f}\n"
                                    f"- Blockers: {len(m['project']['blockers'])}\n")
        return files

    def department_files(self, tasks) -> dict[str, str]:
        """Per-department HISTORY.md (chronological record) and BOARD.md (that department's vision board)."""
        s = self.o.store
        out: dict[str, str] = {}
        gates = s.q("SELECT * FROM gates ORDER BY id")
        usage = s.q("SELECT task_id, SUM(cost_usd) c, SUM(input_tokens+output_tokens+cache_read+cache_write) t FROM usage GROUP BY task_id")
        cost = {u["task_id"]: u for u in usage}
        props = s.q("SELECT * FROM proposals ORDER BY ts")
        msgs = s.q("SELECT * FROM messages ORDER BY ts")
        defects = s.q("SELECT * FROM defects ORDER BY ts")
        import time as _t
        for d in self.o.registry.departments.values():
            mine = sorted([t for t in tasks if t.department == d.id], key=lambda t: t.created_at)
            if not mine and not any(p["department"] == d.id for p in props) and not any(
                    m["to_dept"] == d.id or m["from_dept"] == d.id for m in msgs) and not any(g["reviewer"] in {a.id for a in d.agents} for g in gates):
                continue
            h = [f"# {d.name} — history", "", "Written by the orchestrator. Newest last.", ""]
            for t in mine:
                when = _t.strftime("%Y-%m-%d %H:%M", _t.localtime(t.created_at))
                c = cost.get(t.id, {})
                h += [f"## {t.id} — {t.title}", f"- {when} · milestone {t.milestone or '-'} · stage {t.stage} · agent **{self.o.registry.display(t.agent)}**",
                      f"- Status **{t.status}** after {t.attempts} attempt(s) · risk {t.result.get('effective_risk', t.risk)}"
                      f" · spend ${float(c.get('c') or 0):.3f} · {int(c.get('t') or 0):,} tokens"]
                tg = [g for g in gates if g["task_id"] == t.id]
                if tg:
                    h.append("- Gates: " + "; ".join(f"a{g['attempt']} {g['gate']} {g['decision']} ({self.o.registry.display(g['reviewer'])})" for g in tg))
                if t.result.get("summary"):
                    h.append(f"- Summary: {t.result['summary'][:600]}")
                for f in t.feedback[-3:]:
                    h.append(f"- Feedback received: {f[:300]}")
                h.append("")
            reviewed = [g for g in gates if g["reviewer"] in {a.id for a in d.agents}]
            if reviewed:
                h += ["## Gate decisions made by this department", ""]
                h += [f"- {g['task_id']} {g['gate']} → {g['decision']} ({self.o.registry.display(g['reviewer'])})" for g in reviewed]
            out[self.o.layout.org(f"departments/{d.id}/HISTORY.md")] = "\n".join(h) + "\n"
            b = [f"# {d.name} — vision board", "", f"Lead: {d.lead.display}. Team: " +
                 ", ".join(a.display for a in d.specialists) + ". Shared board: {self.o.layout.org('vision-board/')}.", ""]
            dp = [p for p in props if p["department"] == d.id]
            b += ["## Proposals from this department", _table(dp, ["id", "status", "title", "recommendation"])]
            b += ["## Requests received", _table([m for m in msgs if m["to_dept"] == d.id], ["id", "from_dept", "kind", "task_id", "status", "body"])]
            b += ["## Requests sent", _table([m for m in msgs if m["from_dept"] == d.id], ["id", "to_dept", "kind", "task_id", "status", "body"])]
            b += ["## Defects owned", _table([x for x in defects if x["department"] == d.id], ["id", "severity", "task_id", "title", "status"])]
            findings = [{"task": g["task_id"], "gate": g["gate"], "decision": g["decision"], "by": g["reviewer"], "notes": (g["notes"] or "")[:200]}
                        for g in gates if any(t.id == g["task_id"] for t in mine) and g["decision"] not in ("PASS", "APPROVED", "SKIPPED")]
            b += ["## Review findings on our work", _table(findings, ["task", "gate", "decision", "by", "notes"])]
            out[self.o.layout.org(f"departments/{d.id}/BOARD.md")] = "\n".join(b) + "\n"
        return out

    def sync(self) -> None:
        self.o.git.commit_system_files(self.files(), "chore(orchestrator): sync tasks, vision board, quality registers")
