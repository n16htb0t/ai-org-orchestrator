"""All dashboard numbers, computed from persistent state (never cached guesses)."""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import TYPE_CHECKING

from ..core.models import STAGES

if TYPE_CHECKING:
    from ..core.engine import Orchestrator


def metrics(o: "Orchestrator") -> dict:
    s = o.store
    tasks = s.tasks()
    work = [t for t in tasks if t.kind in ("work", "discovery")]
    done = [t for t in work if t.status == "completed"]
    status = Counter(t.status for t in tasks)
    usage = s.q("SELECT * FROM usage")
    gates = s.q("SELECT * FROM gates")
    defects = s.q("SELECT * FROM defects")

    stages = {}
    for st in STAGES:
        ts = [t for t in work if t.stage == st]
        if ts:
            stages[st] = {"total": len(ts), "completed": sum(t.status == "completed" for t in ts),
                          "pct": round(100 * sum(t.status == "completed" for t in ts) / len(ts))}
    current_stage = next((st for st in STAGES if st in stages and stages[st]["pct"] < 100), "maintenance" if work else "discovery")
    milestones = defaultdict(lambda: {"total": 0, "completed": 0})
    for t in work:
        milestones[t.milestone or "-"]["total"] += 1
        milestones[t.milestone or "-"]["completed"] += t.status == "completed"
    active_ms = next((m for m, v in sorted(milestones.items()) if v["completed"] < v["total"]), None)
    blockers = [{"id": t.id, "title": t.title, "department": t.department, "status": t.status}
                for t in tasks if t.status in ("blocked", "failed")]

    by_dept_cost = defaultdict(float)
    by_model_cost = defaultdict(float)
    by_agent = defaultdict(lambda: {"calls": 0, "ok": 0, "fail": 0, "tokens": 0, "cost": 0.0, "models": set()})
    for u in usage:
        by_dept_cost[u["department"]] += u["cost_usd"]
        by_model_cost[u["model"]] += u["cost_usd"]
        a = by_agent[u["agent"]]
        a["calls"] += 1; a["ok"] += u["success"]; a["fail"] += 1 - u["success"]
        a["tokens"] += u["input_tokens"] + u["output_tokens"] + u["cache_read"] + u["cache_write"]
        a["cost"] += u["cost_usd"]; a["models"].add(u["model"])
    total_cost = sum(by_dept_cost.values())
    rework = sum(u["cost_usd"] for u in usage if u["purpose"] == "work" and any(
        t.id == u["task_id"] and t.attempts > 1 for t in work))

    current = {t.agent: t.id for t in tasks if t.status in ("in_progress", "review") and t.agent}
    agents = [{"agent": k, "department": o.registry.agents[k].department if k in o.registry.agents else "?",
               "title": o.registry.agents[k].title if k in o.registry.agents else k,
               "status": "active" if k in current else "idle", "current_task": current.get(k),
               "models": sorted(v["models"]), "calls": v["calls"], "success_rate": round(v["ok"] / v["calls"], 2),
               "failures": v["fail"], "tokens": v["tokens"], "cost_usd": round(v["cost"], 4)}
              for k, v in sorted(by_agent.items(), key=lambda kv: -kv[1]["cost"])]

    depts = []
    for d in o.registry.departments.values():
        dt = [t for t in tasks if t.department == d.id]
        c = Counter(t.status for t in dt)
        accepted = sum(1 for t in dt if t.status == "completed")
        attempts = sum(t.attempts for t in dt if t.attempts)
        depts.append({"id": d.id, "name": d.name, "lead": d.lead.title, "specialists": len(d.specialists),
                      "active_agents": sum(1 for t in dt if t.status in ("in_progress", "review")),
                      "tasks": dict(c), "completed": accepted,
                      "pending": sum(c[x] for x in ("backlog", "assigned", "in_progress", "review", "delegated")),
                      "blocked": c["blocked"] + c["failed"],
                      "rework_rate": round(1 - accepted / attempts, 2) if attempts else 0,
                      "spend_usd": round(by_dept_cost.get(d.id, 0), 4), "budget_usd": o.dept_budget(d)})

    gate_counts = defaultdict(Counter)
    for g in gates:
        gate_counts[g["gate"]][g["decision"]] += 1
    open_def = [d for d in defects if d["status"] == "open"]
    integ = s.q("SELECT result, COUNT(*) n FROM integrations GROUP BY result")
    in_review = [t.id for t in tasks if t.status == "review"]
    approvals = s.q("SELECT * FROM approvals WHERE status='pending' ORDER BY ts")
    props = s.q("SELECT status, COUNT(*) n FROM proposals GROUP BY status")
    qa = gate_counts.get("qa", Counter())
    qa_total = sum(qa.values())
    return {
        "project": {"name": o.project_name, "progress_pct": round(100 * len(done) / len(work)) if work else 0,
                    "tasks_total": len(tasks), "status": dict(status), "current_stage": current_stage,
                    "active_milestone": active_ms, "milestones": dict(milestones), "blockers": blockers,
                    "health": "red" if any(d["severity"] in ("P0", "P1") for d in open_def) or len(blockers) > 3
                    else "amber" if blockers or approvals else "green"},
        "sdlc": stages,
        "departments": depts,
        "qa": {"gate_runs": qa_total, "passed": qa.get("PASS", 0), "failed": qa.get("FAIL", 0),
               "errors": qa.get("ERROR", 0), "pass_rate": round(qa.get("PASS", 0) / qa_total, 2) if qa_total else None,
               "open_defects": len(open_def), "defects_by_severity": dict(Counter(d["severity"] for d in open_def)),
               "defects_fixed": sum(1 for d in defects if d["status"] == "fixed"),
               "release_ready": not any(d["severity"] in ("P0", "P1") for d in open_def) and bool(work)
               and all(t.status == "completed" for t in work),
               "gates": {k: dict(v) for k, v in gate_counts.items()}},
        "agents": agents,
        "integration": {"results": {r["result"]: r["n"] for r in integ}, "awaiting_gates": in_review,
                        "open_branches": [t.branch for t in tasks if t.branch and t.status not in ("completed", "cancelled")]},
        "cost": {"total_usd": round(total_cost, 4), "by_department": {k: round(v, 4) for k, v in by_dept_cost.items()},
                 "by_model": {k: round(v, 4) for k, v in by_model_cost.items()},
                 "tokens": {"input": sum(u["input_tokens"] for u in usage), "output": sum(u["output_tokens"] for u in usage),
                            "cache_read": sum(u["cache_read"] for u in usage), "cache_write": sum(u["cache_write"] for u in usage)},
                 "per_completed_task": round(total_cost / len(done), 4) if done else None,
                 "rework_usd": round(rework, 4), "calls": len(usage),
                 "budget_usd": o.total_budget()},
        "vision_board": {"proposals": {r["status"]: r["n"] for r in props}, "pending_approvals": approvals},
    }
