"""Dashboard HTTP server (stdlib). Read-only JSON API + single-page UI; approvals are done via the CLI."""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HTML_PATH = Path(__file__).parent / "index.html"


def org_tree(orch) -> dict:
    tasks = orch.store.tasks()
    usage = orch.store.q("SELECT agent, COUNT(*) calls, SUM(success) ok, SUM(cost_usd) cost, "
                         "SUM(input_tokens+output_tokens+cache_read+cache_write) tokens, MAX(model) model "
                         "FROM usage GROUP BY agent")
    u = {r["agent"]: r for r in usage}
    by_agent: dict[str, list] = {}
    for t in tasks:
        if t.agent:
            by_agent.setdefault(t.agent, []).append({"id": t.id, "title": t.title, "status": t.status})
    gate_by = {}
    for g in orch.store.q("SELECT reviewer, task_id, gate, decision FROM gates ORDER BY id"):
        gate_by.setdefault(g["reviewer"], []).append(g)
    depts = []
    for d in orch.registry.departments.values():
        def node(a):
            ts = by_agent.get(a.id, [])
            st = u.get(a.id, {})
            active = [t for t in ts if t["status"] in ("in_progress", "review")]
            return {"id": a.id, "title": a.title, "role": a.role, "focus": a.focus,
                    "status": "active" if active else ("worked" if st or ts else "idle"),
                    "tasks": ts, "gates": gate_by.get(a.id, [])[-20:], "calls": st.get("calls", 0),
                    "ok": st.get("ok", 0) or 0, "cost": round(st.get("cost", 0) or 0, 4),
                    "tokens": st.get("tokens", 0) or 0, "model": st.get("model")}
        dt = [t for t in tasks if t.department == d.id]
        depts.append({"id": d.id, "name": d.name, "gate_role": d.gate_role, "tier": d.tier,
                      "write": d.write, "lead": node(d.lead), "specialists": [node(a) for a in d.specialists],
                      "counts": {s: sum(t.status == s for t in dt) for s in {t.status for t in dt}}})
    return {"name": orch.project_name, "departments": depts}


def timeseries(orch) -> dict:
    usage = orch.store.q("SELECT ts, cost_usd, input_tokens+output_tokens+cache_read+cache_write tok, department, purpose "
                         "FROM usage ORDER BY ts")
    done = orch.store.q("SELECT ts FROM events WHERE type='status' AND data LIKE '%\"new\": \"completed\"%' ORDER BY ts")
    return {"usage": usage, "completed": [r["ts"] for r in done]}


def task_detail(orch, tid: str) -> dict | None:
    t = orch.store.get_task(tid)
    if not t:
        return None
    return {"task": t.__dict__, "gates": orch.store.gate_records(tid),
            "events": orch.store.q("SELECT ts, actor, type, data FROM events WHERE task_id=? ORDER BY id DESC LIMIT 60", (tid,)),
            "defects": orch.store.q("SELECT * FROM defects WHERE task_id=?", (tid,)),
            "usage": orch.store.q("SELECT ts, agent, purpose, model, cost_usd, success FROM usage WHERE task_id=? ORDER BY ts", (tid,)),
            "children": [c.__dict__ for c in orch.store.tasks(parent_id=tid)]}


def serve(orch, host: str = "127.0.0.1", port: int = 8765) -> None:
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/":
                return self._send(200, HTML_PATH.read_bytes(), "text/html; charset=utf-8")
            if u.path == "/api/org":
                return self._send(200, json.dumps(org_tree(orch), default=str).encode(), "application/json")
            if u.path == "/api/timeseries":
                return self._send(200, json.dumps(timeseries(orch)).encode(), "application/json")
            if u.path == "/api/task":
                d = task_detail(orch, parse_qs(u.query).get("id", [""])[0])
                return self._send(200 if d else 404, json.dumps(d, default=str).encode(), "application/json")
            if u.path == "/api/summary":
                return self._send(200, json.dumps(orch.summary(), default=list).encode(), "application/json")
            if u.path == "/api/tasks":
                rows = [t.__dict__ for t in orch.store.tasks()]
                return self._send(200, json.dumps(rows, default=str).encode(), "application/json")
            if u.path == "/api/events":
                tid = parse_qs(u.query).get("task", [None])[0]
                rows = orch.store.q("SELECT * FROM events WHERE (? IS NULL OR task_id=?) ORDER BY id DESC LIMIT 120", (tid, tid))
                return self._send(200, json.dumps(rows).encode(), "application/json")
            self._send(404, b"not found", "text/plain")

    srv = ThreadingHTTPServer((host, port), H)
    print(f"dashboard: http://{host}:{port}")
    srv.serve_forever()
