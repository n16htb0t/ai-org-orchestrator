"""Dashboard HTTP server (stdlib, localhost). JSON API + single-page UI.

Write actions (approve/reject gates, budgets, releases; accept/reject proposals) require a per-process token that is
only embedded in the page served to this browser, so other websites cannot trigger them (CSRF)."""
from __future__ import annotations

import json
import secrets
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HTML_PATH = Path(__file__).parent / "index.html"


def _agent_node(a, by_agent, u, gate_by):
    ts = by_agent.get(a.id, [])
    st = u.get(a.id, {})
    active = [t for t in ts if t["status"] in ("in_progress", "review")]
    return {"id": a.id, "name": a.name, "display": a.display, "title": a.title, "role": a.role, "focus": a.focus,
            "status": "active" if active else ("worked" if st or ts else "idle"),
            "tasks": ts, "gates": gate_by.get(a.id, [])[-20:], "calls": st.get("calls", 0),
            "ok": st.get("ok", 0) or 0, "cost": round(st.get("cost", 0) or 0, 4),
            "tokens": st.get("tokens", 0) or 0, "model": st.get("model")}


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
    gate_by: dict[str, list] = {}
    for g in orch.store.q("SELECT reviewer, task_id, gate, decision FROM gates ORDER BY id"):
        gate_by.setdefault(g["reviewer"], []).append(g)
    running = {r["agent"] for r in orch.store.q("SELECT agent FROM runs WHERE status='running'")}
    depts = []
    for d in orch.registry.departments.values():
        dt = [t for t in tasks if t.department == d.id]
        lead = _agent_node(d.lead, by_agent, u, gate_by)
        specs = [_agent_node(a, by_agent, u, gate_by) for a in d.specialists]
        for n in [lead, *specs]:
            if n["id"] in running:
                n["status"] = "active"
        depts.append({"id": d.id, "name": d.name, "gate_role": d.gate_role, "tier": d.tier, "budget": orch.dept_budget(d),
                      "write": d.write, "lead": lead, "specialists": specs,
                      "counts": {s: sum(t.status == s for t in dt) for s in {t.status for t in dt}}})
    return {"name": orch.project_name, "human": orch.human, "departments": depts}


def human_inbox(orch) -> dict:
    """Everything waiting on the human reviewer, with enough context to decide."""
    items = []
    for a in orch.store.q("SELECT * FROM approvals WHERE status='pending' ORDER BY ts"):
        item = dict(a)
        if a["kind"] == "gate":
            t = orch.store.get_task(a["subject"].split("#")[0])
            if t:
                item["task"] = {"id": t.id, "title": t.title, "department": t.department, "owner": orch.registry.display(t.agent),
                                "summary": t.result.get("summary", ""), "files": t.result.get("files", [])[:40],
                                "branch": t.branch, "risk": t.result.get("effective_risk", t.risk), "acceptance": t.acceptance}
                item["gates"] = [dict(g, reviewer=orch.registry.display(g["reviewer"])) for g in orch.store.gate_records(t.id, t.attempts)]
        elif a["kind"] == "milestone":
            item["milestone"] = orch.milestone_state(a["subject"])
            item["tasks"] = [{"id": t.id, "title": t.title, "department": t.department, "status": t.status,
                              "summary": t.result.get("summary", "")[:300]} for t in orch.store.tasks(milestone=a["subject"])
                             if t.kind in ("work", "discovery")]
        items.append(item)
    decided = orch.store.q("SELECT * FROM approvals WHERE status!='pending' ORDER BY decided_at DESC LIMIT 30")
    return {"human": orch.human, "pending": items, "decided": decided, "github": orch.store.kv_get("github_url")}


def timeseries(orch) -> dict:
    usage = orch.store.q("SELECT ts, cost_usd, input_tokens+output_tokens+cache_read+cache_write tok, department, purpose, "
                         "prompt_chars FROM usage ORDER BY ts")
    done = orch.store.q("SELECT ts FROM events WHERE type='status' AND data LIKE '%\"new\": \"completed\"%' ORDER BY ts")
    return {"usage": usage, "completed": [r["ts"] for r in done]}


def task_detail(orch, tid: str) -> dict | None:
    t = orch.store.get_task(tid)
    if not t:
        return None
    return {"task": t.__dict__, "gates": orch.store.gate_records(tid),
            "events": orch.store.q("SELECT ts, actor, type, data FROM events WHERE task_id=? ORDER BY id DESC LIMIT 60", (tid,)),
            "defects": orch.store.q("SELECT * FROM defects WHERE task_id=?", (tid,)),
            "usage": orch.store.q("SELECT ts, agent, purpose, model, cost_usd, success, prompt_chars FROM usage WHERE task_id=? ORDER BY ts", (tid,)),
            "runs": orch.store.q("SELECT id, agent, purpose, model, started, ended, status FROM runs WHERE task_id=? ORDER BY id", (tid,)),
            "children": [c.__dict__ for c in orch.store.tasks(parent_id=tid)]}


def _short(v, n=220) -> str:
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    return s if len(s) <= n else s[: n - 1] + "…"


def parse_transcript(path: str, tail: int | None = None) -> list[dict]:
    """Turn a stream-json transcript into readable steps: thinking/text, tool calls, tool results, final result."""
    p = Path(path)
    if not p.exists():
        return []
    lines = p.read_text(errors="replace").splitlines()
    out: list[dict] = []
    for line in lines:
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        t = d.get("type")
        if t == "system" and d.get("subtype") == "init":
            out.append({"k": "start", "text": f"session started · {d.get('model', '')}"})
        elif t == "assistant":
            for c in d.get("message", {}).get("content", []):
                if c.get("type") == "text" and c.get("text", "").strip():
                    out.append({"k": "say", "text": _short(c["text"], 600)})
                elif c.get("type") == "tool_use":
                    inp = c.get("input", {}) or {}
                    arg = inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("path") or inp.get("url") or inp
                    out.append({"k": "tool", "tool": c.get("name"), "text": _short(arg, 260)})
        elif t == "user":
            for c in d.get("message", {}).get("content", []) if isinstance(d.get("message", {}).get("content"), list) else []:
                if c.get("type") == "tool_result":
                    content = c.get("content")
                    if isinstance(content, list):
                        content = " ".join(x.get("text", "") for x in content if isinstance(x, dict))
                    out.append({"k": "err" if c.get("is_error") else "out", "text": _short(content or "", 300)})
        elif t == "result":
            out.append({"k": "end", "text": f"{d.get('subtype')} · ${float(d.get('total_cost_usd') or 0):.3f} · "
                                            f"{d.get('num_turns', '?')} turns · {int(d.get('duration_ms') or 0) / 1000:.0f}s"})
    return out[-tail:] if tail else out


def runs(orch, active_only: bool) -> list[dict]:
    sql = "SELECT r.*, t.title FROM runs r LEFT JOIN tasks t ON t.id=r.task_id "
    sql += "WHERE r.status='running' ORDER BY r.id" if active_only else "ORDER BY r.id DESC LIMIT 200"
    rows = orch.store.q(sql)
    for r in rows:
        if r["status"] == "running":
            r["tail"] = parse_transcript(r["log_path"], 8)
    return rows


def git_show(orch, path: str) -> str:
    p = subprocess.run(["git", "show", f"{orch.git.int_ref}:{path}"], cwd=orch.repo, capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else ""


def department(orch, did: str) -> dict | None:
    if did not in orch.registry.departments:
        return None
    tree = next(d for d in org_tree(orch)["departments"] if d["id"] == did)
    tasks = [t.__dict__ for t in orch.store.tasks(department=did)]
    cost = orch.store.q("SELECT COALESCE(SUM(cost_usd),0) c, COALESCE(SUM(input_tokens+output_tokens+cache_read+cache_write),0) t, "
                        "COUNT(*) n FROM usage WHERE department=?", (did,))[0]
    return {"tree": tree, "tasks": tasks, "cost": cost,
            "history": git_show(orch, f"departments/{did}/HISTORY.md"), "board": git_show(orch, f"departments/{did}/BOARD.md"),
            "proposals": orch.store.q("SELECT * FROM proposals WHERE department=? ORDER BY ts DESC", (did,)),
            "inbox": orch.store.q("SELECT * FROM messages WHERE to_dept=? ORDER BY ts DESC LIMIT 50", (did,)),
            "defects": orch.store.q("SELECT * FROM defects WHERE department=? ORDER BY ts DESC", (did,))}


def context_stats(orch) -> dict:
    by = orch.store.q("SELECT purpose, COUNT(*) n, AVG(prompt_chars) avg_prompt, AVG(context_docs) docs, "
                      "SUM(input_tokens) inp, SUM(cache_read) cr, SUM(cache_write) cw, SUM(output_tokens) outp "
                      "FROM usage GROUP BY purpose")
    corpus = sum(p.stat().st_size for g in ("PROJECT_*.md", "shared/**/*", "departments/**/*.md")
                 for p in orch.repo.glob(g) if p.is_file())
    cached = orch.store.q("SELECT COUNT(*) n FROM kv WHERE key LIKE 'ctx:%'")[0]["n"]
    tot = orch.store.q("SELECT COALESCE(SUM(input_tokens),0) i, COALESCE(SUM(cache_read),0) r, COALESCE(SUM(cache_write),0) w, "
                       "COALESCE(AVG(prompt_chars),0) p FROM usage")[0]
    allin = tot["i"] + tot["r"] + tot["w"]
    return {"by_purpose": by, "doc_corpus_chars": corpus, "cached_docs": cached,
            "avg_prompt_chars": round(tot["p"]), "max_context_chars": orch.policy["context"]["max_context_chars"],
            "prompt_cache_hit_rate": round(tot["r"] / allin, 3) if allin else None,
            "context_reduction": round(1 - tot["p"] / corpus, 3) if corpus and tot["p"] else None,
            "summary_limit_chars": orch.policy["context"]["max_summary_chars"]}


def serve(orch, host: str = "127.0.0.1", port: int = 8765) -> None:
    token = secrets.token_urlsafe(24)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code: int, body, ctype: str = "application/json") -> None:
            if not isinstance(body, (bytes, bytearray)):
                body = json.dumps(body, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            routes = {
                "/api/summary": lambda: orch.summary(),
                "/api/tasks": lambda: [t.__dict__ for t in orch.store.tasks()],
                "/api/org": lambda: org_tree(orch),
                "/api/timeseries": lambda: timeseries(orch),
                "/api/context": lambda: context_stats(orch),
                "/api/runs": lambda: runs(orch, q.get("active") == "1"),
                "/api/proposals": lambda: orch.store.q("SELECT * FROM proposals ORDER BY ts DESC"),
                "/api/human": lambda: human_inbox(orch),
                "/api/events": lambda: orch.store.q("SELECT * FROM events WHERE (? IS NULL OR task_id=?) ORDER BY id DESC LIMIT 120",
                                                    (q.get("task"), q.get("task"))),
            }
            if u.path == "/":
                return self._send(200, HTML_PATH.read_text().replace("__ORCH_TOKEN__", token).encode(), "text/html; charset=utf-8")
            if u.path in routes:
                return self._send(200, routes[u.path]())
            if u.path == "/api/task":
                d = task_detail(orch, q.get("id", ""))
                return self._send(200 if d else 404, d)
            if u.path == "/api/department":
                d = department(orch, q.get("id", ""))
                return self._send(200 if d else 404, d)
            if u.path == "/api/log":
                row = orch.store.q("SELECT * FROM runs WHERE id=?", (q.get("run", "0"),))
                if not row:
                    return self._send(404, {"error": "no run"})
                return self._send(200, {"run": row[0], "steps": parse_transcript(row[0]["log_path"])})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.headers.get("X-Orch-Token") != token:
                return self._send(403, {"error": "bad token"})
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                return self._send(400, {"error": "bad json"})
            u = urlparse(self.path).path
            try:
                if u == "/api/approve":
                    row = orch.store.decide_approval(body["id"], bool(body.get("approve")), f"human:{orch.human['name']}",
                                                     body.get("note", ""))
                    if row["kind"] == "release" and row["status"] == "approved":
                        sha = orch.git.promote(orch.git.integration, orch.git.main)
                        orch.push(orch.git.main)
                        row["released"] = sha
                    return self._send(200, row)
                if u == "/api/proposal":
                    return self._send(200, orch.decide_proposal(body["id"], bool(body.get("accept")), f"human:{orch.human['name']}",
                                                                body.get("note", ""), body.get("department") or None))
            except KeyError as e:
                return self._send(404, {"error": f"unknown {e}"})
            self._send(404, {"error": "not found"})

    srv = ThreadingHTTPServer((host, port), H)
    print(f"dashboard: http://{host}:{port}")
    srv.serve_forever()
