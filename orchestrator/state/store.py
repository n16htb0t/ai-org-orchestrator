"""Persistent state (SQLite, WAL). Every mutation also appends an audit event; history is never deleted."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable

from ..core.models import STATUSES, Task, new_id, now

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY, title TEXT, department TEXT, description TEXT, kind TEXT, agent TEXT,
  parent_id TEXT, milestone TEXT, stage TEXT, status TEXT, priority INT, risk TEXT, complexity INT,
  acceptance TEXT, requirements TEXT, depends_on TEXT, attempts INT, depth INT, branch TEXT,
  feedback TEXT, result TEXT, created_at REAL, updated_at REAL
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, task_id TEXT, actor TEXT, type TEXT, data TEXT
);
CREATE TABLE IF NOT EXISTS gates (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, task_id TEXT, attempt INT, gate TEXT,
  reviewer TEXT, decision TEXT, commit_sha TEXT, notes TEXT
);
CREATE TABLE IF NOT EXISTS usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, task_id TEXT, agent TEXT, department TEXT, purpose TEXT,
  model TEXT, input_tokens INT, output_tokens INT, cache_read INT, cache_write INT, cost_usd REAL,
  duration_sec REAL, success INT
);
CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY, ts REAL, from_dept TEXT, to_dept TEXT, kind TEXT, task_id TEXT, body TEXT, status TEXT
);
CREATE TABLE IF NOT EXISTS defects (
  id TEXT PRIMARY KEY, ts REAL, task_id TEXT, department TEXT, severity TEXT, title TEXT, environment TEXT,
  steps TEXT, expected TEXT, actual TEXT, evidence TEXT, requirement TEXT, status TEXT, verification TEXT
);
CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY, ts REAL, kind TEXT, subject TEXT, detail TEXT, status TEXT,
  decided_at REAL, decided_by TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS proposals (
  id TEXT PRIMARY KEY, ts REAL, department TEXT, task_id TEXT, title TEXT, problem TEXT, recommendation TEXT,
  evidence TEXT, impact TEXT, cost TEXT, risks TEXT, dependencies TEXT, status TEXT
);
CREATE TABLE IF NOT EXISTS integrations (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, task_id TEXT, branch TEXT, result TEXT, commit_sha TEXT, notes TEXT
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS notes (
  id TEXT PRIMARY KEY, ts REAL, task_id TEXT, author TEXT, kind TEXT, text TEXT, active INT DEFAULT 1
);
CREATE TABLE IF NOT EXISTS memory (
  id TEXT PRIMARY KEY, ts REAL, department TEXT, task_id TEXT, source TEXT, kind TEXT, text TEXT, tags TEXT,
  uses INT DEFAULT 0, active INT DEFAULT 1
);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, agent TEXT, department TEXT, purpose TEXT, model TEXT,
  started REAL, ended REAL, status TEXT, log_path TEXT, prompt_chars INT, error TEXT
);
"""
MIGRATIONS = [  # additive only; safe while an older process is still writing
    ("defects", "attempt", "INT DEFAULT 1"),
    ("usage", "prompt_chars", "INT DEFAULT 0"),
    ("usage", "context_docs", "INT DEFAULT 0"),
    ("proposals", "decided_by", "TEXT"),
    ("proposals", "decision_note", "TEXT"),
    ("proposals", "task_created", "TEXT"),
    ("runs", "pid", "INT"),
]


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=10000")
        self.db.executescript(SCHEMA)
        for table, col, decl in MIGRATIONS:
            cols = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")

    # -- low level -------------------------------------------------------------
    def q(self, sql: str, args: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self.db.execute(sql, tuple(args)).fetchall()]

    def x(self, sql: str, args: Iterable[Any] = ()) -> None:
        with self._lock:
            self.db.execute(sql, tuple(args))

    def event(self, type_: str, task_id: str | None = None, actor: str = "orchestrator", **data: Any) -> None:
        self.x("INSERT INTO events(ts,task_id,actor,type,data) VALUES(?,?,?,?,?)",
               (now(), task_id, actor, type_, json.dumps(data, default=str)))

    # -- tasks -----------------------------------------------------------------
    def add_task(self, task: Task, actor: str = "orchestrator") -> Task:
        row = task.to_row()
        cols = ",".join(row)
        with self._lock:
            self.db.execute(f"INSERT INTO tasks({cols}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
        self.event("task_created", task.id, actor, title=task.title, department=task.department, kind=task.kind)
        return task

    def get_task(self, task_id: str) -> Task | None:
        rows = self.q("SELECT * FROM tasks WHERE id=?", (task_id,))
        return Task.from_row(rows[0]) if rows else None

    def tasks(self, **where: Any) -> list[Task]:
        sql, args = "SELECT * FROM tasks", []
        if where:
            sql += " WHERE " + " AND ".join(f"{k}=?" for k in where)
            args = list(where.values())
        return [Task.from_row(r) for r in self.q(sql + " ORDER BY priority, created_at", args)]

    def save_task(self, task: Task) -> None:
        task.updated_at = now()
        row = task.to_row()
        sets = ",".join(f"{k}=?" for k in row if k != "id")
        self.x(f"UPDATE tasks SET {sets} WHERE id=?", [v for k, v in row.items() if k != "id"] + [task.id])

    def set_status(self, task: Task, status: str, actor: str = "orchestrator", **why: Any) -> None:
        if status not in STATUSES:
            raise ValueError(status)
        old = task.status
        task.status = status
        self.save_task(task)
        self.event("status", task.id, actor, old=old, new=status, **why)

    # -- gates / usage / misc ----------------------------------------------------
    def record_gate(self, task_id: str, attempt: int, gate: str, reviewer: str, decision: str,
                    commit_sha: str | None, notes: str = "") -> None:
        self.x("INSERT INTO gates(ts,task_id,attempt,gate,reviewer,decision,commit_sha,notes) VALUES(?,?,?,?,?,?,?,?)",
               (now(), task_id, attempt, gate, reviewer, decision, commit_sha, notes[:4000]))
        self.event("gate", task_id, reviewer, gate=gate, decision=decision, commit=commit_sha)

    def gate_records(self, task_id: str, attempt: int | None = None) -> list[dict[str, Any]]:
        if attempt is None:
            return self.q("SELECT * FROM gates WHERE task_id=? ORDER BY id", (task_id,))
        return self.q("SELECT * FROM gates WHERE task_id=? AND attempt=? ORDER BY id", (task_id, attempt))

    def record_usage(self, task_id: str | None, agent: str, department: str, purpose: str, r: Any,
                     prompt_chars: int = 0, context_docs: int = 0) -> None:
        self.x("INSERT INTO usage(ts,task_id,agent,department,purpose,model,input_tokens,output_tokens,cache_read,"
               "cache_write,cost_usd,duration_sec,success,prompt_chars,context_docs) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (now(), task_id, agent, department, purpose, r.model, r.input_tokens, r.output_tokens,
                r.cache_read_tokens, r.cache_write_tokens, r.cost_usd, r.duration_sec, int(r.ok),
                prompt_chars, context_docs))

    def start_run(self, task_id: str, agent: str, department: str, purpose: str, model: str, log_path: str,
                  prompt_chars: int) -> int:
        with self._lock:
            cur = self.db.execute("INSERT INTO runs(task_id,agent,department,purpose,model,started,status,log_path,"
                                  "prompt_chars) VALUES(?,?,?,?,?,?,?,?,?)",
                                  (task_id, agent, department, purpose, model, now(), "running", log_path, prompt_chars))
            return int(cur.lastrowid)

    def set_run_pid(self, run_id: int, pid: int) -> None:
        self.x("UPDATE runs SET pid=? WHERE id=?", (pid, run_id))

    def end_run(self, run_id: int, ok: bool, error: str | None) -> None:
        self.x("UPDATE runs SET ended=?, status=?, error=? WHERE id=?", (now(), "ok" if ok else "failed", error, run_id))

    def spend(self, department: str | None = None) -> float:
        if department:
            rows = self.q("SELECT COALESCE(SUM(cost_usd),0) c FROM usage WHERE department=?", (department,))
        else:
            rows = self.q("SELECT COALESCE(SUM(cost_usd),0) c FROM usage")
        return float(rows[0]["c"])

    def add_message(self, from_dept: str, to_dept: str, kind: str, task_id: str | None, body: dict) -> str:
        mid = new_id("MSG")
        self.x("INSERT INTO messages(id,ts,from_dept,to_dept,kind,task_id,body,status) VALUES(?,?,?,?,?,?,?,?)",
               (mid, now(), from_dept, to_dept, kind, task_id, json.dumps(body), "open"))
        self.event("message", task_id, from_dept, to=to_dept, kind=kind, id=mid)
        return mid

    def add_defect(self, task_id: str, department: str, d: dict, attempt: int = 1) -> str:
        did = new_id("DEF")
        sev = d.get("severity", "P2")
        self.x("INSERT INTO defects(id,ts,task_id,department,severity,title,environment,steps,expected,actual,evidence,"
               "requirement,status,verification,attempt) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (did, now(), task_id, department, sev if sev in ("P0", "P1", "P2", "P3", "P4") else "P2",
                d.get("title", "")[:300], d.get("environment", "task worktree"), d.get("steps", ""),
                d.get("expected", ""), d.get("actual", ""), d.get("evidence", ""), d.get("requirement", ""),
                "open", "", attempt))
        self.event("defect", task_id, "qa", id=did, severity=sev)
        return did

    def request_approval(self, kind: str, subject: str, detail: str = "") -> str:
        existing = self.q("SELECT id FROM approvals WHERE kind=? AND subject=? AND status='pending'", (kind, subject))
        if existing:
            return existing[0]["id"]
        aid = new_id("APR")
        self.x("INSERT INTO approvals(id,ts,kind,subject,detail,status,decided_at,decided_by,note) VALUES(?,?,?,?,?,?,?,?,?)",
               (aid, now(), kind, subject, detail, "pending", None, None, None))
        self.event("approval_requested", None, "orchestrator", id=aid, kind=kind, subject=subject)
        return aid

    def decide_approval(self, aid: str, approved: bool, by: str, note: str = "") -> dict:
        rows = self.q("SELECT * FROM approvals WHERE id=?", (aid,))
        if not rows:
            raise KeyError(aid)
        self.x("UPDATE approvals SET status=?, decided_at=?, decided_by=?, note=? WHERE id=?",
               ("approved" if approved else "rejected", now(), by, note, aid))
        self.event("approval_decided", None, by, id=aid, approved=approved)
        return self.q("SELECT * FROM approvals WHERE id=?", (aid,))[0]

    def approved(self, kind: str, subject: str) -> bool:
        return bool(self.q("SELECT 1 FROM approvals WHERE kind=? AND subject=? AND status='approved'", (kind, subject)))

    def add_proposal(self, department: str, task_id: str | None, p: dict) -> str:
        pid = new_id("PROP")
        self.x("INSERT INTO proposals(id,ts,department,task_id,title,problem,recommendation,evidence,impact,cost,risks,"
               "dependencies,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (pid, now(), department, task_id, p.get("title", "")[:200], p.get("problem", ""),
                p.get("recommendation", ""), p.get("evidence", ""), p.get("impact", ""), p.get("cost", ""),
                p.get("risks", ""), p.get("dependencies", ""), "pending"))
        self.event("proposal", task_id, department, id=pid)
        return pid

    # -- human notes & directives ---------------------------------------------------
    def add_note(self, task_id: str | None, author: str, text: str, kind: str = "note") -> str:
        nid = new_id("NOTE" if kind == "note" else "DIR")
        self.x("INSERT INTO notes(id,ts,task_id,author,kind,text,active) VALUES(?,?,?,?,?,?,1)",
               (nid, now(), task_id, author, kind, text[:4000]))
        self.event(kind, task_id, author, id=nid, text=text[:200])
        return nid

    def notes_for(self, task_id: str) -> list[dict]:
        return self.q("SELECT * FROM notes WHERE task_id=? AND kind='note' AND active=1 ORDER BY ts", (task_id,))

    def directives(self) -> list[dict]:
        return self.q("SELECT * FROM notes WHERE kind='directive' AND active=1 ORDER BY ts")

    def deactivate_note(self, nid: str) -> None:
        self.x("UPDATE notes SET active=0 WHERE id=?", (nid,))

    # -- memory ---------------------------------------------------------------------
    def add_memory(self, department: str | None, text: str, source: str, kind: str = "lesson",
                   task_id: str | None = None, tags: str = "") -> str | None:
        text = " ".join(text.split())[:800]
        if not text or self.q("SELECT 1 FROM memory WHERE text=? AND COALESCE(department,'')=COALESCE(?, '') AND active=1",
                              (text, department)):
            return None
        mid = new_id("MEM")
        self.x("INSERT INTO memory(id,ts,department,task_id,source,kind,text,tags) VALUES(?,?,?,?,?,?,?,?)",
               (mid, now(), department, task_id, source, kind, text, tags))
        self.event("memory", task_id, source, id=mid, department=department, kind=kind)
        return mid

    def kv_get(self, key: str) -> str | None:
        rows = self.q("SELECT value FROM kv WHERE key=?", (key,))
        return rows[0]["value"] if rows else None

    def kv_set(self, key: str, value: str) -> None:
        self.x("INSERT INTO kv(key,value,ts) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, ts=excluded.ts",
               (key, value, now()))
