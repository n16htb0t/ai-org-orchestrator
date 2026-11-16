"""MCP stdio server for the AI organization (JSON-RPC 2.0, one message per line).

Claude Code launches it as `python3 -m orchestrator -C <org repo> mcp` (see `orch claude-setup`). Every tool acts as
the human Project Owner, through the same engine APIs the CLI and dashboard use, so every action is audited.
stdout carries only JSON-RPC; anything else (engine logs, prints) goes to stderr.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import traceback
from pathlib import Path
from typing import Any, Callable

from .. import cli

SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
LATEST = "2025-06-18"
SERVER_INFO = {"name": "orch", "title": "AI Organization (orch)", "version": "0.1.0"}
INSTRUCTIONS = ("Tools to observe and steer an AI software organization. You act as the human Project Owner & Main "
                "Reviewer. Start with orch_status and orch_inbox; approve or request changes on pending items, answer "
                "agent questions, add notes to tasks or org-wide directives, pause/resume the org, and start a "
                "background run with orch_run_background.")


def log(*a: Any) -> None:
    print("[orch-mcp]", *a, file=sys.stderr, flush=True)


def _str(**props: Any) -> dict:
    return {"type": "string", **props}


def _obj(props: dict | None = None, required: list[str] | None = None) -> dict:
    s: dict = {"type": "object", "properties": props or {}}
    if required:
        s["required"] = required
    return s


TASK_ID = {"task_id": _str(description="Task id, e.g. T-1a2b3c")}


class Server:
    def __init__(self, repo: str | Path):
        self.repo = Path(repo).resolve()
        self.procs: dict[int, subprocess.Popen] = {}
        T = self._tool
        self.tools: dict[str, tuple[str, dict, Callable[..., Any]]] = {}
        T("orch_status", "Project status: progress, stage, milestone, health, spend, blockers, pending approvals, "
          "pause state and whether a background run is active.", _obj(), self.status)
        T("orch_tasks", "List tasks (id, status, milestone, department, owner, attempts, title). Optional filters.",
          _obj({"status": _str(description="backlog|assigned|in_progress|delegated|blocked|review|completed|failed|cancelled"),
                "department": _str(), "milestone": _str(), "limit": {"type": "integer", "default": 200}}), self.tasks)
        T("orch_task", "Full detail of one task: fields, gate records, notes, open questions and recent events.",
          _obj(TASK_ID, ["task_id"]), self.task)
        T("orch_inbox", "Everything waiting on the human: pending approvals (gates, vision, milestones, org design, "
          "releases, budgets) and agent questions with their options.", _obj(), self.inbox)
        T("orch_approve", "Approve a pending approval (APR-...). Org-design approvals are applied; release approvals "
          "promote integration to main, push and publish a release.",
          _obj({"id": _str(description="Approval id (APR-...)"), "note": _str()}, ["id"]), self.approve)
        T("orch_request_changes", "Reject a pending approval and send the note back to the team as feedback.",
          _obj({"id": _str(), "note": _str(description="What to change")}, ["id", "note"]), self.request_changes)
        T("orch_answer", "Answer an agent's question (approval of kind 'question'); the answer reaches the task as a note.",
          _obj({"id": _str(), "answer": _str()}, ["id", "answer"]), self.answer)
        T("orch_note", "Add instructions to a task; injected into every later prompt for it. restart=true stops the "
          "running agent so it restarts now with the note.",
          _obj({**TASK_ID, "text": _str(), "restart": {"type": "boolean", "default": False}}, ["task_id", "text"]), self.note)
        T("orch_directive_add", "Add an org-wide standing directive included in every agent's system prompt.",
          _obj({"text": _str()}, ["text"]), self.directive_add)
        T("orch_pause", "Pause the organization: no new agent work starts until resumed.",
          _obj({"reason": _str()}), self.pause)
        T("orch_resume", "Resume the organization after a pause (also clears a provider-quota pause).", _obj(), self.resume)
        T("orch_stop", "Stop a task now: kill its running agent; the task parks as blocked.",
          _obj(TASK_ID, ["task_id"]), self.stop)
        T("orch_retry", "Retry a task from scratch (attempts reset, back to assigned).", _obj(TASK_ID, ["task_id"]), self.retry)
        T("orch_unblock", "Put a blocked task back to work.", _obj(TASK_ID, ["task_id"]), self.unblock)
        T("orch_override", "Human override (supreme authority): record an approved override and put a blocked or "
          "failed task back to work.", _obj({**TASK_ID, "reason": _str()}, ["task_id"]), self.override)
        T("orch_add_task", "Create a task for a department.",
          _obj({"title": _str(), "department": _str(description="Department id, e.g. backend"), "description": _str(),
                "acceptance": {"type": "array", "items": {"type": "string"}}, "milestone": _str(),
                "risk": _str(enum=["low", "medium", "high", "critical"], default="medium")},
               ["title", "department"]), self.add_task)
        T("orch_scout", "Create a competitive-intelligence / open-source scan task (findings become Vision Board proposals).",
          _obj({"label": _str()}), self.scout)
        T("orch_memory_add", "Add a fact to team memory (for one department, or everyone when department is omitted).",
          _obj({"text": _str(), "department": _str()}, ["text"]), self.memory_add)
        T("orch_run_background", "Start `orch run` detached (output to run.log in the project's state dir, ~/.orch/projects/<id>/). Refuses if a run is already active.",
          _obj({"milestone": _str(), "no_wait": {"type": "boolean", "default": False,
                                                 "description": "exit when only human-waiting items remain"}}),
          self.run_background)

    def _tool(self, name: str, desc: str, schema: dict, fn: Callable[..., Any]) -> None:
        self.tools[name] = (desc, schema, fn)

    # ------------------------------------------------------------------ engine access
    def orch(self):
        from ..core.engine import Orchestrator
        o = Orchestrator(self.repo)
        o.log = lambda m: log(m)
        return o

    # ------------------------------------------------------------------ tools
    def status(self) -> dict:
        o = self.orch()
        s = o.summary()
        p = s["project"]
        paused, why = o.control.paused()
        return {"project": {k: p[k] for k in ("name", "progress_pct", "tasks_total", "status", "current_stage",
                                              "active_milestone", "health")},
                "blockers": p["blockers"][:25],
                "cost": {"total_usd": s["cost"]["total_usd"], "budget_usd": s["cost"]["budget_usd"]},
                "qa": {k: s["qa"][k] for k in ("gate_runs", "passed", "failed", "open_defects", "defects_by_severity")},
                "pending_approvals": len(s["vision_board"]["pending_approvals"]),
                "pending_questions": len(cli.pending_questions(o)),
                "paused": paused, "pause_reason": why, "background_run": self._running_pid(),
                "human": o.human}

    def tasks(self, status: str | None = None, department: str | None = None, milestone: str | None = None,
              limit: int = 200) -> list[dict]:
        o = self.orch()
        where = {k: v for k, v in (("status", status), ("department", department), ("milestone", milestone)) if v}
        return [{"id": t.id, "status": t.status, "milestone": t.milestone, "department": t.department,
                 "owner": o.registry.display(t.agent) if t.agent else None, "attempts": t.attempts, "risk": t.risk,
                 "title": t.title} for t in o.store.tasks(**where)][: int(limit)]

    def task(self, task_id: str) -> dict:
        o = self.orch()
        t = o.store.get_task(task_id)
        if not t:
            raise KeyError(f"no such task: {task_id}")
        ev = o.store.q("SELECT ts, actor, type, data FROM events WHERE task_id=? ORDER BY id DESC LIMIT 40", (task_id,))
        return {"task": t.__dict__, "owner": o.registry.display(t.agent) if t.agent else None,
                "gates": o.store.gate_records(t.id), "notes": o.store.notes_for(t.id),
                "open_questions": o.control.open_questions(t.id), "events": list(reversed(ev))}

    def inbox(self) -> dict:
        o = self.orch()
        rows = o.store.q("SELECT id, ts, kind, subject, detail FROM approvals WHERE status='pending' AND kind!='question' ORDER BY ts")
        return {"reviewer": f"{o.human['name']} ({o.human['title']})", "approvals": rows,
                "questions": cli.pending_questions(o),
                "how": "orch_approve(id) | orch_request_changes(id, note) | orch_answer(id, answer)"}

    def approve(self, id: str, note: str = "") -> str:
        return "\n".join(cli.decide(self.orch(), id, True, note))

    def request_changes(self, id: str, note: str) -> str:
        if not note:
            raise ValueError("note is required: tell the team what to change")
        return "\n".join(cli.decide(self.orch(), id, False, note))

    def answer(self, id: str, answer: str) -> str:
        o = self.orch()
        row = o.control.answer(id, answer, cli.human_id(o))
        return f"{row['id']} answered; task {row['subject'].split(':')[0]} receives it as a note"

    def note(self, task_id: str, text: str, restart: bool = False) -> str:
        o = self.orch()
        if not o.store.get_task(task_id):
            raise KeyError(f"no such task: {task_id}")
        return f"{o.control.note(task_id, text, cli.human_id(o), restart=bool(restart))} added to {task_id}"

    def directive_add(self, text: str) -> str:
        o = self.orch()
        return f"directive {o.control.directive(text, cli.human_id(o))} added"

    def pause(self, reason: str = "") -> str:
        o = self.orch()
        o.control.pause(cli.human_id(o), reason)
        return "organization paused"

    def resume(self) -> str:
        o = self.orch()
        o.control.resume(cli.human_id(o))
        return "organization resumed"

    def _ctl(self, action: str, task_id: str) -> str:
        o = self.orch()
        if not o.store.get_task(task_id):
            raise KeyError(f"no such task: {task_id}")
        getattr(o.control, action)(task_id, cli.human_id(o))
        return f"{task_id} -> {o.store.get_task(task_id).status}"

    def stop(self, task_id: str) -> str:
        return self._ctl("stop", task_id)

    def retry(self, task_id: str) -> str:
        return self._ctl("retry", task_id)

    def unblock(self, task_id: str) -> str:
        return self._ctl("unblock", task_id)

    def override(self, task_id: str, reason: str = "") -> str:
        return cli.override(self.orch(), task_id, reason)

    def add_task(self, title: str, department: str, description: str = "", acceptance: list | None = None,
                 milestone: str | None = None, risk: str = "medium") -> dict:
        o = self.orch()
        t = o.create_task(actor=cli.human_id(o), title=title, department=department, description=description or "",
                          milestone=milestone, risk=risk or "medium", acceptance=list(acceptance or []))
        if t is None:
            return {"created": False, "reason": "duplicate of an existing task (same title, department, milestone)"}
        return {"created": True, "id": t.id, "department": t.department, "owner": o.registry.display(t.agent) if t.agent else None}

    def scout(self, label: str | None = None) -> str:
        o = self.orch()
        t = o.scout(label)
        return f"scout task {t.id} created" if t else "a scan with this label already exists"

    def memory_add(self, text: str, department: str | None = None) -> str:
        o = self.orch()
        if department:
            o.registry.dept(department)
        mid = o.store.add_memory(department or None, text, "human", "fact")
        return f"memory {mid} added" if mid else "already known; not added"

    # ------------------------------------------------------------------ background run
    @property
    def state(self) -> Path:
        from ..core.layout import state_dir
        return state_dir(self.repo)

    @property
    def pid_file(self) -> Path:
        return self.state / "run.pid"

    def _running_pid(self) -> int | None:
        try:
            pid = int(self.pid_file.read_text().strip())
        except (OSError, ValueError):
            return None
        proc = self.procs.get(pid)
        if proc is not None and proc.poll() is not None:
            return None                                   # our own child exited (reaped)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        except PermissionError:
            return pid
        try:                                              # a zombie is not a running orchestrator
            if Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1].startswith("Z"):
                return None
        except (OSError, IndexError):
            pass
        return pid

    def run_background(self, milestone: str | None = None, no_wait: bool = False) -> dict:
        pid = self._running_pid()
        if pid:
            raise RuntimeError(f"an orchestrator run is already active (pid {pid}); see {self.state / 'run.log'}")
        self.state.mkdir(parents=True, exist_ok=True)
        cmd = [sys.executable, "-m", "orchestrator", "-C", str(self.repo), "run"]
        if milestone:
            cmd += ["--milestone", milestone]
        if no_wait:
            cmd.append("--no-wait")
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(x for x in (str(cli.PKG_ROOT), env.get("PYTHONPATH", "")) if x)
        logf = open(self.state / "run.log", "ab")
        try:
            proc = subprocess.Popen(cmd, cwd=self.repo, stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
                                    env=env, start_new_session=True)
        finally:
            logf.close()
        self.procs[proc.pid] = proc
        self.pid_file.write_text(str(proc.pid))
        return {"started": True, "pid": proc.pid, "log": str(self.state / "run.log"), "command": " ".join(cmd)}

    # ------------------------------------------------------------------ JSON-RPC
    def handle(self, msg: Any) -> Any:
        if isinstance(msg, list):                          # legacy batch
            out = [r for r in (self.handle(m) for m in msg) if r is not None]
            return out or None
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            if isinstance(msg, dict) and "method" not in msg and ("result" in msg or "error" in msg):
                return None                                # a response to something we never sent; ignore
            return _err(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
        method, mid, params = msg["method"], msg.get("id"), msg.get("params") or {}
        is_note = "id" not in msg
        try:
            if method == "initialize":
                v = params.get("protocolVersion")
                res = {"protocolVersion": v if v in SUPPORTED_VERSIONS else LATEST,
                       "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS}
            elif method == "ping":
                res = {}
            elif method == "tools/list":
                res = {"tools": [{"name": n, "description": d, "inputSchema": s} for n, (d, s, _) in self.tools.items()]}
            elif method == "tools/call":
                name = params.get("name")
                if name not in self.tools:
                    return None if is_note else _err(mid, -32602, f"Unknown tool: {name}")
                res = self.call(name, params.get("arguments") or {})
            elif method.startswith("notifications/"):
                return None
            else:
                return None if is_note else _err(mid, -32601, f"Method not found: {method}")
        except Exception as e:  # noqa: BLE001
            log(traceback.format_exc())
            return None if is_note else _err(mid, -32603, f"Internal error: {e}")
        return None if is_note else {"jsonrpc": "2.0", "id": mid, "result": res}

    def call(self, name: str, args: dict) -> dict:
        fn = self.tools[name][2]
        try:
            out = fn(**args)
            text = out if isinstance(out, str) else json.dumps(out, indent=1, default=str, ensure_ascii=False)
            return {"content": [{"type": "text", "text": text}], "isError": False}
        except Exception as e:  # noqa: BLE001
            log(f"tool {name} failed:\n{traceback.format_exc()}")
            return {"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True}


def _err(mid: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def serve(repo: str | Path, stdin=None, stdout=None) -> int:
    """Run the stdio loop. By default fd 1 is reserved for protocol output and everything else is sent to stderr."""
    if stdout is None:
        out = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
        os.dup2(2, 1)                                      # child processes and stray prints land on stderr
        sys.stdout = sys.stderr
    else:
        out = stdout
    inp = stdin if stdin is not None else sys.stdin.buffer
    if hasattr(signal, "SIGPIPE"):
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    server = Server(repo)
    log(f"serving {server.repo}")
    for raw in inp:
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply: Any = _err(None, -32700, "Parse error")
        else:
            reply = server.handle(msg)
        if reply is not None:
            out.write(json.dumps(reply, ensure_ascii=False, default=str) + "\n")
            out.flush()
    return 0
