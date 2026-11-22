"""Human oversight: pause/resume, stop/retry/cancel/unblock tasks, notes on tasks, org-wide directives, and answers
to agent questions. Used by the CLI, the dashboard and the MCP server; every action is audited."""
from __future__ import annotations

import json
import os
import re
import signal
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..core.engine import Orchestrator


class HumanControl:
    def __init__(self, orch: "Orchestrator"):
        self.o = orch

    # -- organization -----------------------------------------------------------
    def pause(self, by: str, reason: str = "") -> None:
        self.o.store.kv_set("paused", "1")
        self.o.store.event("paused", None, by, reason=reason)

    def resume(self, by: str) -> None:
        self.o.store.kv_set("paused", "0")
        self.o.store.kv_set("pause_until", "0")
        self.o.store.event("resumed", None, by)

    def paused(self) -> tuple[bool, str]:
        if self.o.store.kv_get("paused") == "1":
            return True, "paused by a human"
        until = float(self.o.store.kv_get("pause_until") or 0)
        if until > time.time():
            if self._quota_probe_ok():
                self.o.store.kv_set("pause_until", "0")
                self.o.store.event("quota_resumed_early", None, "orchestrator")
                return False, ""
            return True, f"provider usage limit; resuming at {time.strftime('%H:%M', time.localtime(until))}"
        return False, ""

    def _quota_probe_ok(self) -> bool:
        """Reset times are often in another timezone or limits lift early: every `quota_probe_min` minutes send a
        tiny request to the provider and resume as soon as it answers."""
        every = float(self.o.ex.get("quota_probe_min", 10)) * 60
        last = float(self.o.store.kv_get("quota_probe_at") or 0)
        if every <= 0 or time.time() - last < every:
            return False
        self.o.store.kv_set("quota_probe_at", str(time.time()))
        try:
            return bool(self.o.probe_provider())
        except Exception:   # noqa: BLE001 - a failed probe just means: still paused
            return False

    def pause_for_quota(self, error: str) -> float:
        """Usage-limit errors are not task failures: pause the org until the provider's reset time."""
        until = time.time() + 60 * float(self.o.ex.get("quota_pause_min", 30))
        m = re.search(r"resets\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", error or "", re.I)
        if m:
            h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
            if ap == "pm" and h < 12:
                h += 12
            if ap == "am" and h == 12:
                h = 0
            lt = time.localtime()
            cand = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, mi, 0, 0, 0, -1))
            if cand <= time.time():
                cand += 86400
            until = cand + 60          # small grace; reset times may be in another timezone, so cap below
            until = min(until, time.time() + 6 * 3600)
        if until > float(self.o.store.kv_get("pause_until") or 0):
            self.o.store.kv_set("pause_until", str(until))
            self.o.store.event("quota_pause", None, "orchestrator", until=until, error=(error or "")[:200])
            self.o.notifier.send("quota", "Provider usage limit reached",
                                 f"Pausing new work until {time.strftime('%H:%M', time.localtime(until))}.")
        return until

    # -- tasks ------------------------------------------------------------------
    def stop(self, task_id: str, by: str) -> int:
        """Stop a task now: flag it and kill its running agent process group. It parks as blocked."""
        self.o.store.kv_set(f"stop:{task_id}", "1")
        killed = 0
        for r in self.o.store.q("SELECT pid FROM runs WHERE task_id=? AND status='running' AND pid IS NOT NULL", (task_id,)):
            try:
                os.killpg(int(r["pid"]), signal.SIGTERM)
                killed += 1
            except (ProcessLookupError, PermissionError, OSError):
                pass
        t = self.o.store.get_task(task_id)
        if t and t.status in ("backlog", "assigned"):
            self.o.store.set_status(t, "blocked", actor=by, reason="stopped by human")
            self.o.store.kv_set(f"stop:{task_id}", "0")
        self.o.store.event("stop_requested", task_id, by, killed=killed)
        return killed

    def stop_requested(self, task_id: str) -> bool:
        return self.o.store.kv_get(f"stop:{task_id}") == "1"

    def clear_stop(self, task_id: str) -> None:
        self.o.store.kv_set(f"stop:{task_id}", "0")

    def retry(self, task_id: str, by: str, reset_attempts: bool = True) -> None:
        t = self.o.store.get_task(task_id)
        self.clear_stop(task_id)
        if reset_attempts:
            t.attempts = 0
        self.o.store.save_task(t)
        self.o.store.set_status(t, "assigned", actor=by, reason="retry requested by human")
        self._reopen_parents(t, by)

    def _reopen_parents(self, t, by: str) -> None:
        """A parent that failed only because this subtask failed waits for its children again."""
        pid = t.parent_id
        while pid:
            parent = self.o.store.get_task(pid)
            if not parent or parent.status != "failed":
                break
            kids = [k for k in self.o.store.tasks() if k.parent_id == parent.id]
            if any(k.status in ("failed", "cancelled") for k in kids):
                break
            self.o.store.set_status(parent, "delegated", actor=by, reason=f"subtask {t.id} retried")
            pid = parent.parent_id

    def unblock(self, task_id: str, by: str) -> None:
        t = self.o.store.get_task(task_id)
        self.clear_stop(task_id)
        self.o.store.set_status(t, "assigned", actor=by, reason="unblocked by human")

    def cancel(self, task_id: str, by: str) -> None:
        self.stop(task_id, by)
        t = self.o.store.get_task(task_id)
        self.o.store.set_status(t, "cancelled", actor=by, reason="cancelled by human")
        self.o.prs.close(t, f"Cancelled by {self.o.human['name']}.")

    def note(self, task_id: str, text: str, by: str, restart: bool = False) -> str:
        """Add instructions to a task. They are injected into every later prompt for that task.
        restart=True stops the running agent so it restarts immediately with the note."""
        nid = self.o.store.add_note(task_id, by, text, "note")
        if restart:
            t = self.o.store.get_task(task_id)
            if t and t.status in ("in_progress", "review"):
                self.stop(task_id, by)
                self.o.store.kv_set(f"restart:{task_id}", "1")
        return nid

    def directive(self, text: str, by: str) -> str:
        """Org-wide standing instruction from the project owner, included in every agent's system prompt."""
        return self.o.store.add_note(None, by, text, "directive")

    # -- questions from agents ------------------------------------------------------
    def ask(self, task_id: str, agent_id: str, q: dict) -> str:
        detail = json.dumps({"question": q.get("question", "")[:1000], "context": q.get("context", "")[:1500],
                             "options": (q.get("options") or [])[:6], "blocking": bool(q.get("blocking")),
                             "recommendation": str(q.get("recommendation", ""))[:800],
                             "agent": agent_id})
        aid = self.o.store.request_approval("question", f"{task_id}: {q.get('question', '')[:90]}", detail)
        self.o.notifier.send("question", f"{self.o.registry.display(agent_id)} asks",
                             f"[{task_id}] {q.get('question', '')}\nOptions: {', '.join(q.get('options') or []) or 'free text'}"
                             + (f"\nRecommended: {q['recommendation']}" if q.get("recommendation") else ""))
        return aid

    def answer(self, approval_id: str, answer: str, by: str) -> dict:
        row = self.o.store.decide_approval(approval_id, True, by, answer)
        task_id = row["subject"].split(":")[0]
        q = json.loads(row["detail"] or "{}").get("question", "")
        self.o.store.add_note(task_id, by, f"Answer to your question “{q}”: {answer}", "note")
        return row

    def open_questions(self, task_id: str) -> list[dict]:
        return self.o.store.q("SELECT * FROM approvals WHERE kind='question' AND status='pending' AND subject LIKE ?",
                              (f"{task_id}:%",))
