"""Supervision loop: keeps agents, subagents and the human loop efficient and fast. Runs inside the scheduler every
`[watchdog] tick_sec`. Detects and acts on: slow agent runs, rework loops, spend spikes, stale human items, stalls.
Every alert is an audited event, shown on the dashboard, and (optionally) pushed to the human."""
from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..core.engine import Orchestrator


class Watchdog:
    def __init__(self, orch: "Orchestrator"):
        self.o = orch
        w = orch.policy.get("watchdog", {})
        self.tick_sec = float(w.get("tick_sec", 30))
        self.slow_run_min = float(w.get("slow_run_min", 20))
        self.rework_attempts = int(w.get("rework_attempts", 2))
        self.spend_15min = float(w.get("max_spend_per_15min_usd", 15))
        self.human_stale_min = float(w.get("human_stale_min", 30))
        self.stall_min = float(w.get("stall_min", 45))
        self._last = 0.0

    def _alert(self, key: str, kind: str, title: str, text: str, task_id: str | None = None, notify: str | None = None,
               every_sec: float = 3600) -> bool:
        last = float(self.o.store.kv_get(f"wd:{key}") or 0)
        if time.time() - last < every_sec:
            return False
        self.o.store.kv_set(f"wd:{key}", str(time.time()))
        self.o.store.event("watchdog", task_id, "watchdog", kind=kind, title=title, text=text[:400])
        alerts = json.loads(self.o.store.kv_get("watchdog_alerts") or "[]")[-49:]
        alerts.append({"ts": time.time(), "kind": kind, "title": title, "text": text[:300], "task": task_id})
        self.o.store.kv_set("watchdog_alerts", json.dumps(alerts))
        if notify:
            self.o.notifier.send(notify, title, text)
        return True

    def tick(self, force: bool = False) -> list[str]:
        if not force and time.time() - self._last < self.tick_sec:
            return []
        self._last = time.time()
        s, now, fired = self.o.store, time.time(), []
        # 1. slow agent runs
        for r in s.q("SELECT id, task_id, agent, purpose, started FROM runs WHERE status='running'"):
            mins = (now - r["started"]) / 60
            if mins > self.slow_run_min and self._alert(f"slow:{r['id']}", "slow_run",
                                                         f"{self.o.registry.display(r['agent'])} running {mins:.0f} min",
                                                         f"{r['purpose']} on {r['task_id']}. Stop it from the dashboard or "
                                                         f"`orch stop {r['task_id']}` if it looks stuck.", r["task_id"]):
                fired.append("slow_run")
        # 2. rework loops: same task rejected repeatedly -> lesson + escalate
        for t in s.tasks():
            if t.status in ("assigned", "in_progress") and t.attempts >= self.rework_attempts and t.feedback:
                if self._alert(f"rework:{t.id}:{t.attempts}", "rework_loop", f"{t.id} on attempt {t.attempts + 1}",
                               f"[{t.department}] {t.title}: last feedback — {t.feedback[-1][:200]}", t.id, "failed",
                               every_sec=10 ** 9):
                    self.o.store.add_memory(t.department, f"Avoid repeat rejection on '{t.title[:80]}': {t.feedback[-1][:250]}",
                                            "gate", "lesson", t.id)
                    fired.append("rework_loop")
        # 3. spend spike -> pause (the human resumes)
        recent = s.q("SELECT COALESCE(SUM(cost_usd),0) c FROM usage WHERE ts>?", (now - 900,))[0]["c"]
        if self.o.policy.get("budgets", {}).get("enabled", False) and recent > self.spend_15min \
                and self.o.store.kv_get("paused") != "1":
            self.o.control.pause("watchdog", f"spend ${recent:.2f} in 15 min exceeds ${self.spend_15min}")
            self._alert("spend", "spend_spike", "Paused: spend spike", f"${recent:.2f} in the last 15 minutes. "
                        "Resume from the dashboard or `orch resume`.", notify="approval", every_sec=900)
            fired.append("spend_spike")
        # 4. human items waiting too long
        stale = s.q("SELECT id, kind, subject, ts FROM approvals WHERE status='pending' AND ts<?", (now - self.human_stale_min * 60,))
        if stale and self._alert("human_stale", "human_waiting", f"{len(stale)} item(s) waiting for you",
                                 "; ".join(f"{a['kind']} {a['subject']}" for a in stale[:5]), notify="approval"):
            fired.append("human_waiting")
        # 5. stall: work exists but nothing completed for a while
        last_done = s.q("SELECT MAX(ts) t FROM events WHERE type='status' AND data LIKE ?",
                        ('%"new": "completed"%',))[0]["t"] or 0
        active = s.q("SELECT COUNT(*) n FROM runs WHERE status='running'")[0]["n"]
        if active and last_done and now - last_done > self.stall_min * 60 and \
                self._alert("stall", "stall", "No task completed recently",
                            f"{active} agent(s) running, last completion {int((now - last_done) / 60)} min ago."):
            fired.append("stall")
        return fired
