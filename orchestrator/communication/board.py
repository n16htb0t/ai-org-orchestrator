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
        files["tasks/INDEX.json"] = json.dumps(index, indent=1) + "\n"
        folder = {"backlog": "backlog", "assigned": "assigned", "in_progress": "in-progress", "delegated": "in-progress",
                  "blocked": "blocked", "review": "review", "rejected": "rejected", "completed": "completed",
                  "failed": "blocked", "cancelled": "rejected"}
        by_folder: dict[str, list[dict]] = {v: [] for v in folder.values()}
        for r in index:
            by_folder[folder[r["status"]]].append(r)
        for f, rows in by_folder.items():
            files[f"tasks/{f}/README.md"] = f"# Tasks: {f}\n\n" + _table(rows, ["id", "department", "status", "milestone", "title"])

        props = s.q("SELECT * FROM proposals ORDER BY ts")
        files["vision-board/PROPOSALS.md"] = "# Proposals\n\nSubmitted by departments; the Project Manager decides.\n\n" + "".join(
            f"## {p['id']} — {p['title']}\n- Department: {p['department']} (task {p['task_id']})\n- Status: {p['status']}\n"
            f"- Problem: {p['problem']}\n- Recommendation: {p['recommendation']}\n- Evidence: {p['evidence']}\n"
            f"- Expected impact: {p['impact']}\n- Estimated cost: {p['cost']}\n- Risks: {p['risks']}\n"
            f"- Dependencies: {p['dependencies']}\n\n" for p in props if not p["title"].lower().startswith("open question"))
        files["vision-board/OPEN-QUESTIONS.md"] = "# Open questions\n\n" + "".join(
            f"- **{p['title']}** ({p['department']}): {p['problem']} — assumed default: {p['recommendation']} [{p['status']}]\n"
            for p in props if p["title"].lower().startswith("open question"))
        approvals = s.q("SELECT * FROM approvals ORDER BY ts")
        files["vision-board/DECISIONS.md"] = "# Decisions and approvals\n\n" + _table(
            approvals, ["id", "kind", "subject", "status", "decided_by", "note"])
        msgs = s.q("SELECT * FROM messages ORDER BY ts DESC LIMIT 200")
        files["vision-board/DISCUSSIONS.md"] = "# Inter-department messages (latest 200)\n\n" + _table(
            msgs, ["id", "from_dept", "to_dept", "kind", "task_id", "status", "body"])
        defects = s.q("SELECT * FROM defects ORDER BY ts")
        files["quality/defects/DEFECTS.md"] = "# Defect register\n\n" + _table(
            defects, ["id", "severity", "department", "task_id", "title", "requirement", "status", "verification"])
        trace = []
        for t in tasks:
            for req in t.requirements or ["-"]:
                gates = s.gate_records(t.id, t.attempts) if t.attempts else []
                trace.append({"requirement": req, "task": t.id, "title": t.title, "status": t.status,
                              "gates": ", ".join(f"{g['gate']}:{g['decision']}" for g in gates)})
        trace.sort(key=lambda r: r["requirement"])
        files["quality/traceability.md"] = "# Requirements traceability matrix\n\n" + _table(
            trace, ["requirement", "task", "title", "status", "gates"])
        from ..dashboard.metrics import metrics
        m = metrics(self.o)
        files["tasks/STATUS.md"] = (f"# Orchestration status\n\n- Progress: {m['project']['progress_pct']}%\n"
                                    f"- Current stage: {m['project']['current_stage']}\n"
                                    f"- Active milestone: {m['project']['active_milestone']}\n"
                                    f"- Spend: ${m['cost']['total_usd']:.2f}\n"
                                    f"- Blockers: {len(m['project']['blockers'])}\n")
        return files

    def sync(self) -> None:
        self.o.git.commit_system_files(self.files(), "chore(orchestrator): sync tasks, vision board, quality registers")
