"""Dashboard HTTP server (stdlib, localhost). JSON API + single-page UI.

The page polls one light endpoint (/api/state) every few seconds; heavy data (org tree, charts, diffs, file contents,
department detail) is fetched only while the view that needs it is open.

Write actions (approve/reject, answers, pause/resume, task stop/retry/unblock/cancel/override, notes, directives,
memory, proposals) require a per-process token that is only embedded in the page served to this browser, so other
websites cannot trigger them (CSRF). Requests whose Host header is not this server are refused (DNS rebinding)."""
from __future__ import annotations

import json
import re
import secrets
import subprocess
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HTML_PATH = Path(__file__).parent / "index.html"
MAX_BLOB = 300 * 1024          # cap for /api/file and /api/diff payloads
SYSTEM_DOCS = {"BOARD.md", "HISTORY.md", "README.md"}   # orchestrator-generated department files (not deliverables)
LIGHT_TASK = ("id", "title", "department", "kind", "agent", "parent_id", "milestone", "stage", "status", "priority",
              "risk", "attempts", "depends_on", "updated_at")
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def _hired(orch) -> set[str]:
    out = set()
    for e in orch.store.q("SELECT data FROM events WHERE type='hired'"):
        try:
            out.add(json.loads(e["data"] or "{}").get("agent"))
        except json.JSONDecodeError:
            pass
    return out


def _agent_node(a, by_agent, u, gate_by, hired=frozenset()):
    ts = by_agent.get(a.id, [])
    st = u.get(a.id, {})
    active = [t for t in ts if t["status"] in ("in_progress", "review")]
    return {"id": a.id, "name": a.name, "display": a.display, "title": a.title, "role": a.role, "focus": a.focus,
            "department": a.department, "hired": a.id in hired, "skills": list(getattr(a, "skills", ()) or ()),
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
    hired = _hired(orch)
    depts = []
    for d in orch.registry.departments.values():
        dt = [t for t in tasks if t.department == d.id]
        lead = _agent_node(d.lead, by_agent, u, gate_by, hired)
        specs = [_agent_node(a, by_agent, u, gate_by, hired) for a in d.specialists]
        for n in [lead, *specs]:
            if n["id"] in running:
                n["status"] = "active"
        depts.append({"id": d.id, "name": d.name, "gate_role": d.gate_role, "tier": d.tier, "budget": orch.dept_budget(d),
                      "write": d.write, "skills": list(d.skills or []), "lead": lead, "specialists": specs,
                      "counts": {s: sum(t.status == s for t in dt) for s in {t.status for t in dt}}})
    paused, why = orch.control.paused()
    return {"name": orch.project_name, "human": orch.human, "departments": depts,
            "orchestrator": {"paused": paused, "why": why, "running": len(running)}}


def _question(detail: str, orch) -> dict:
    try:
        q = json.loads(detail or "{}")
    except json.JSONDecodeError:
        q = {"question": detail}
    q["agent_display"] = orch.registry.display(q.get("agent"))
    return q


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
                                "branch": t.branch, "risk": t.result.get("effective_risk", t.risk), "acceptance": t.acceptance,
                                "has_diff": bool(t.result.get("work_sha"))}
                item["gates"] = [dict(g, reviewer=orch.registry.display(g["reviewer"])) for g in orch.store.gate_records(t.id, t.attempts)]
        elif a["kind"] == "milestone":
            item["milestone"] = orch.milestone_state(a["subject"])
            item["tasks"] = [{"id": t.id, "title": t.title, "department": t.department, "status": t.status,
                              "summary": t.result.get("summary", "")[:300]} for t in orch.store.tasks(milestone=a["subject"])
                             if t.kind in ("work", "discovery")]
        elif a["kind"] == "question":
            item["question"] = _question(a["detail"], orch)
            item["task_id"] = a["subject"].split(":")[0]
        elif a["kind"] == "org":
            try:
                item["org"] = json.loads(orch.store.kv_get("org_proposal") or "{}")
            except json.JSONDecodeError:
                item["org"] = {}
        items.append(item)
    decided = orch.store.q("SELECT * FROM approvals WHERE status!='pending' ORDER BY decided_at DESC LIMIT 30")
    proposals = orch.store.q("SELECT * FROM proposals WHERE status='pending' ORDER BY ts")
    return {"human": orch.human, "pending": items, "decided": decided, "proposals": proposals,
            "github": orch.store.kv_get("github_url")}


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
            "notes": orch.store.notes_for(tid),
            "questions": [dict(q, question=_question(q["detail"], orch)) for q in orch.control.open_questions(tid)],
            "has_diff": bool(t.result.get("work_sha")),
            "children": [c.__dict__ for c in orch.store.tasks(parent_id=tid)]}


def _short(v, n=220) -> str:
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    return s if len(s) <= n else s[: n - 1] + "…"


def parse_transcript(path: str, tail: int | None = None) -> list[dict]:
    """Turn a stream-json transcript into readable steps: thinking/text, tool calls, tool results, final result."""
    p = Path(path or "")
    if not path or not p.exists():
        return []
    lines = p.read_text(errors="replace").splitlines()
    out: list[dict] = []
    for line in lines:
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(d, dict):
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


def runs(orch, active_only: bool, tail: int = 8) -> list[dict]:
    sql = "SELECT r.*, t.title FROM runs r LEFT JOIN tasks t ON t.id=r.task_id "
    sql += "WHERE r.status='running' ORDER BY r.id" if active_only else "ORDER BY r.id DESC LIMIT 200"
    rows = orch.store.q(sql)
    for r in rows:
        r["display"] = orch.registry.display(r["agent"])
        if r["status"] == "running":
            r["tail"] = parse_transcript(r["log_path"], tail)
    return rows


def _git(orch, *args: str) -> tuple[int, bytes]:
    p = subprocess.run(["git", *args], cwd=orch.repo, capture_output=True)
    return p.returncode, p.stdout


def git_show(orch, path: str) -> str:
    rc, out = _git(orch, "show", f"{orch.git.int_ref}:{path}")
    return out.decode("utf-8", "replace") if rc == 0 else ""


def department(orch, did: str) -> dict | None:
    if did not in orch.registry.departments:
        return None
    tree = next(d for d in org_tree(orch)["departments"] if d["id"] == did)
    tasks = [t.__dict__ for t in orch.store.tasks(department=did)]
    cost = orch.store.q("SELECT COALESCE(SUM(cost_usd),0) c, COALESCE(SUM(input_tokens+output_tokens+cache_read+cache_write),0) t, "
                        "COUNT(*) n FROM usage WHERE department=?", (did,))[0]
    return {"tree": tree, "tasks": tasks, "cost": cost,
            "history": git_show(orch, orch.layout.org(f"departments/{did}/HISTORY.md")),
            "board": git_show(orch, orch.layout.org(f"departments/{did}/BOARD.md")),
            "proposals": orch.store.q("SELECT * FROM proposals WHERE department=? ORDER BY ts DESC", (did,)),
            "inbox": orch.store.q("SELECT * FROM messages WHERE to_dept=? ORDER BY ts DESC LIMIT 50", (did,)),
            "defects": orch.store.q("SELECT * FROM defects WHERE department=? ORDER BY ts DESC", (did,))}


def context_stats(orch) -> dict:
    by = orch.store.q("SELECT purpose, COUNT(*) n, AVG(prompt_chars) avg_prompt, AVG(context_docs) docs, "
                      "SUM(input_tokens) inp, SUM(cache_read) cr, SUM(cache_write) cw, SUM(output_tokens) outp "
                      "FROM usage GROUP BY purpose")
    L = orch.layout
    corpus = sum(p.stat().st_size for g in (L.spec("PROJECT_*.md"), L.org("shared/**/*"), L.org("departments/**/*.md"))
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


# ---------------------------------------------------------------- new: light polling state
def state(orch) -> dict:
    """Everything the always-on parts of the dashboard need, in one cheap request."""
    paused, why = orch.control.paused()
    try:
        alerts = json.loads(orch.store.kv_get("watchdog_alerts") or "[]")[-20:][::-1]
    except json.JSONDecodeError:
        alerts = []
    tasks = []
    for t in orch.store.tasks():
        row = {k: getattr(t, k) for k in LIGHT_TASK}
        row["has_work"] = bool(t.result.get("work_sha"))
        tasks.append(row)
    return {"summary": orch.summary(), "tasks": tasks, "runs": runs(orch, True, tail=6), "inbox": human_inbox(orch),
            "alerts": alerts, "paused": {"paused": paused, "why": why},
            "events": orch.store.q("SELECT id, ts, task_id, actor, type, substr(data,1,400) data FROM events "
                                   "ORDER BY id DESC LIMIT 40"),
            "names": {a.id: a.display for a in orch.registry.agents.values()},
            "departments": [{"id": d.id, "name": d.name} for d in orch.registry.departments.values()],
            "directives": orch.store.directives(), "human": orch.human}


# ---------------------------------------------------------------- new: showcase, files, diffs
def _tree(orch) -> dict[str, int]:
    rc, out = _git(orch, "ls-tree", "-r", "-l", "--full-tree", orch.git.int_ref)
    files = {}
    if rc != 0:
        return files
    for line in out.decode("utf-8", "replace").splitlines():
        meta, _, path = line.partition("\t")
        parts = meta.split()
        if len(parts) == 4 and parts[1] == "blob":
            files[path] = int(parts[3]) if parts[3].isdigit() else 0
    return files


def _org_rel(path: str, layout) -> str | None:
    """Path relative to the org root (None when outside it, e.g. the product under app/)."""
    return path[len(layout.org_prefix):] if path.startswith(layout.org_prefix) else None


def _is_showcase_doc(path: str, layout) -> bool:
    if not path.endswith(".md"):
        return False
    if path.startswith(layout.spec_prefix) and "/" not in path[len(layout.spec_prefix):]:
        return path[len(layout.spec_prefix):].startswith("PROJECT_")
    path = _org_rel(path, layout)
    if path is None:
        return False
    parts = path.split("/")
    if len(parts) == 1:
        return False
    if parts[0] == "departments":
        return not (len(parts) == 3 and parts[2] in SYSTEM_DOCS)
    return path.startswith("shared/knowledge-base/")


def _doc_department(path: str, layout) -> str:
    path = _org_rel(path, layout) or ""
    parts = path.split("/")
    if parts[0] == "departments" and len(parts) > 2:
        return parts[1]
    if path.startswith("shared/knowledge-base/research/"):
        return "research"
    if path.startswith("shared/knowledge-base/competitors/"):
        return "competitive-intelligence"
    if path.startswith("shared/knowledge-base/"):
        return "documentation"
    return "product"


def _category(dept: str, agent: str | None, paths: list[str], src: str) -> str:
    blob = (" ".join(paths) + " " + (agent or "")).lower()
    if dept == "competitive-intelligence" or "/competitors/" in blob:
        return "competitive"
    if "market" in blob:
        return "market"
    if dept == "research":
        return "research"
    if any(p.startswith(src.rstrip("/") + "/") and not p.endswith(".md") for p in paths):
        return "code"
    return "docs"


def _doc_title(path: str) -> str:
    stem = Path(path).stem
    if re.fullmatch(r"T-[0-9a-f]{6,}", stem):
        stem = f"{Path(path).parent.name} {stem}"
    return re.sub(r"[_-]+", " ", stem).strip().capitalize()


def showcase(orch) -> dict:
    """What the organization produced for the human: reports (research, market, competitive), docs and code."""
    src = orch.policy["project"]["source_root"]
    tree = _tree(orch)
    depts = orch.registry.departments
    items, claimed = [], set()
    done = [t for t in orch.store.tasks() if t.status == "completed" and t.kind in ("work", "discovery", "scout")]
    for t in sorted(done, key=lambda t: -(t.updated_at or 0)):
        files = [f for f in t.result.get("files", []) if isinstance(f, str)]
        docs = [{"path": f, "size": tree[f]} for f in files if f.endswith(".md") and f in tree]
        code = [f for f in files if not f.endswith(".md")]
        summary = str(t.result.get("summary", ""))
        if not (docs or code or summary):
            continue
        claimed.update(d["path"] for d in docs)
        items.append({"id": t.id, "kind": "task", "task_id": t.id, "title": t.title, "department": t.department,
                      "department_name": depts[t.department].name if t.department in depts else t.department,
                      "agent": t.agent, "agent_display": orch.registry.display(t.agent), "ts": t.updated_at,
                      "milestone": t.milestone, "summary": summary[:1500], "docs": docs, "code_files": len(code),
                      "files_total": len(files), "has_diff": bool(t.result.get("work_sha")),
                      "category": _category(t.department, t.agent, files, src)})
    for path, size in sorted(tree.items()):
        if path in claimed or not _is_showcase_doc(path, orch.layout):
            continue
        dept = _doc_department(path, orch.layout)
        items.append({"id": f"doc:{path}", "kind": "doc", "task_id": None, "title": _doc_title(path), "department": dept,
                      "department_name": depts[dept].name if dept in depts else dept, "agent": None, "agent_display": None,
                      "ts": None, "summary": "", "docs": [{"path": path, "size": size}], "code_files": 0, "files_total": 1,
                      "has_diff": False, "category": _category(dept, None, [path], src)})
    return {"items": items, "counts": dict(Counter(i["category"] for i in items)), "source_root": src}


def safe_rel_path(path: str | None) -> str:
    """Repo-relative path or ValueError. Absolute paths, drive letters, home refs and '..' are rejected."""
    if not path or "\x00" in path:
        raise ValueError("path is required")
    p = path.replace("\\", "/")
    if p.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", p):
        raise ValueError("absolute paths are not allowed")
    segs = [s for s in p.split("/") if s not in ("", ".")]
    if not segs or any(s == ".." for s in segs):
        raise ValueError("'..' is not allowed in paths")
    return "/".join(segs)


def file_content(orch, path: str) -> dict | None:
    rel = safe_rel_path(path)
    rc, out = _git(orch, "show", f"{orch.git.int_ref}:{rel}")
    if rc != 0:
        return None
    binary = b"\x00" in out[:8000]
    return {"path": rel, "size": len(out), "truncated": len(out) > MAX_BLOB, "binary": binary,
            "content": "" if binary else out[:MAX_BLOB].decode("utf-8", "replace")}


def task_diff(orch, tid: str) -> dict | None:
    """The task's own commits (subject '<task-id>: ...'), as numstat + unified diff, capped at MAX_BLOB."""
    t = orch.store.get_task(tid)
    if not t:
        return None
    ref = t.result.get("work_sha") or (f"refs/heads/{t.branch}" if t.branch and orch.git.branch_exists(t.branch) else None)
    out = {"task": tid, "title": t.title, "commits": [], "files": [], "diff": "", "truncated": False}
    if not ref:
        return out
    rc, log = _git(orch, "log", ref, "--no-merges", "--fixed-strings", f"--grep={tid}:", "-n", "40",
                   "--format=%H%x1f%s%x1f%an%x1f%ct")
    if rc != 0:
        return out
    for line in log.decode("utf-8", "replace").splitlines():
        sha, subj, author, ct = (line.split("\x1f") + ["", "", "", "0"])[:4]
        if subj.startswith(f"{tid}:"):
            out["commits"].append({"sha": sha, "subject": subj, "author": author, "ts": int(ct or 0)})
    out["commits"].reverse()
    stats: dict[str, list[int]] = {}
    chunks, size = [], 0
    for c in out["commits"]:
        _, ns = _git(orch, "show", "--numstat", "--format=", c["sha"])
        for row in ns.decode("utf-8", "replace").splitlines():
            a, _, rest = row.partition("\t")
            d, _, f = rest.partition("\t")
            if f:
                s = stats.setdefault(f, [0, 0])
                s[0] += int(a) if a.isdigit() else 0
                s[1] += int(d) if d.isdigit() else 0
        if size < MAX_BLOB:
            _, patch = _git(orch, "show", "--no-color", "--format=commit %h %s", "--patch", c["sha"])
            text = patch.decode("utf-8", "replace")
            if size + len(text) > MAX_BLOB:
                text = text[: MAX_BLOB - size]
                out["truncated"] = True
            chunks.append(text)
            size += len(text)
        else:
            out["truncated"] = True
    out["files"] = [{"path": f, "add": a, "del": d} for f, (a, d) in sorted(stats.items())]
    out["diff"] = "\n".join(chunks)
    return out


# ---------------------------------------------------------------- new: quality, memory, agent panel
def quality(orch) -> dict:
    gates = orch.store.q("SELECT g.id, g.ts, g.task_id, g.attempt, g.gate, g.reviewer, g.decision, substr(g.notes,1,400) notes, "
                         "t.title FROM gates g LEFT JOIN tasks t ON t.id=g.task_id ORDER BY g.id DESC LIMIT 300")
    for g in gates:
        g["reviewer_display"] = orch.registry.display(g["reviewer"])
    defects = orch.store.q("SELECT id, ts, task_id, department, severity, title, status, verification, substr(actual,1,300) actual "
                           "FROM defects ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, severity, ts DESC LIMIT 500")
    return {"gates": gates, "defects": defects}


def memory_view(orch) -> dict:
    mem = orch.store.q("SELECT id, ts, department, task_id, source, kind, text, uses FROM memory WHERE active=1 "
                       "ORDER BY ts DESC LIMIT 400")
    skills = []
    glob = set(getattr(orch.skills, "global_", []) or [])
    for name, s in orch.skills.all().items():
        ds = [d.id for d in orch.registry.departments.values() if name in (d.skills or [])]
        ags = [a.id for d in orch.registry.departments.values() for a in d.agents if name in (getattr(a, "skills", ()) or ())]
        skills.append({"name": s.name, "description": s.description, "path": s.path, "global": name in glob,
                       "departments": ds, "agents": ags})
    return {"memory": mem, "directives": orch.store.directives(), "skills": skills,
            "departments": [{"id": d.id, "name": d.name} for d in orch.registry.departments.values()]}


def agent_view(orch, aid: str) -> dict | None:
    a = orch.registry.agents.get(aid)
    if not a:
        return None
    d = orch.registry.departments.get(a.department)
    use = orch.store.q("SELECT COUNT(*) calls, COALESCE(SUM(success),0) ok, COALESCE(SUM(cost_usd),0) cost, "
                       "COALESCE(SUM(input_tokens+output_tokens+cache_read+cache_write),0) tokens FROM usage WHERE agent=?", (aid,))[0]
    return {"agent": {"id": a.id, "name": a.name, "display": a.display, "title": a.title, "role": a.role, "focus": a.focus,
                      "department": a.department, "department_name": d.name if d else a.department,
                      "hired": aid in _hired(orch), "skills": [s.name for s in orch.skills.for_agent(a, d)] if d else []},
            "usage": use,
            "tasks": orch.store.q("SELECT id, title, status, milestone, updated_at FROM tasks WHERE agent=? "
                                  "ORDER BY updated_at DESC LIMIT 60", (aid,)),
            "gates": orch.store.q("SELECT g.ts, g.task_id, g.gate, g.decision, substr(g.notes,1,240) notes, t.title FROM gates g "
                                  "LEFT JOIN tasks t ON t.id=g.task_id WHERE g.reviewer=? ORDER BY g.id DESC LIMIT 40", (aid,)),
            "runs": orch.store.q("SELECT id, task_id, purpose, model, started, ended, status FROM runs WHERE agent=? "
                                 "ORDER BY id DESC LIMIT 20", (aid,))}


# ---------------------------------------------------------------- POST actions
class BadRequest(ValueError):
    pass


def _by(orch) -> str:
    return f"human:{orch.human['name']}"


def approve(orch, body: dict) -> tuple[int, dict]:
    rows = orch.store.q("SELECT * FROM approvals WHERE id=?", (body["id"],))
    if not rows:
        raise KeyError(body["id"])
    ok, note = bool(body.get("approve")), str(body.get("note") or "")
    if rows[0]["kind"] == "question" and ok:
        if not note.strip():
            raise BadRequest("an answer is required")
        return 200, orch.control.answer(body["id"], note.strip(), _by(orch))
    row = orch.store.decide_approval(body["id"], ok, _by(orch), note)
    if row["status"] != "approved":
        return 200, row
    try:
        if row["kind"] == "org":
            row["applied"] = orch.org.apply()
        elif row["kind"] == "release":
            sha = orch.git.promote(orch.git.integration, orch.git.main)
            orch.push(orch.git.main)
            row["released"] = sha
            row["release"] = orch.prs.release(sha)
    except Exception as e:  # noqa: BLE001 - the decision is recorded; surface the follow-up failure to the human
        return 500, {"error": f"approved, but applying it failed: {e}", "approval": row}
    return 200, row


def task_action(orch, body: dict) -> dict:
    tid, action = body.get("id") or "", body.get("action") or ""
    t = orch.store.get_task(tid)
    if not t:
        raise KeyError(tid)
    by, c = _by(orch), orch.control
    if action == "stop":
        return {"ok": True, "killed": c.stop(tid, by), "status": orch.store.get_task(tid).status}
    if action == "retry":
        c.retry(tid, by)
    elif action == "unblock":
        c.unblock(tid, by)
    elif action == "cancel":
        c.cancel(tid, by)
    elif action == "note":
        text = str(body.get("text") or "").strip()
        if not text:
            raise BadRequest("note text is required")
        return {"ok": True, "note": c.note(tid, text, by, restart=bool(body.get("restart")))}
    elif action == "override":
        reason = str(body.get("text") or "").strip() or "Human override: merge without the missing gates"
        aid = orch.store.request_approval("override", tid, reason)
        orch.store.decide_approval(aid, True, by, reason)
        if t.status in ("blocked", "failed", "rejected"):
            c.unblock(tid, by)
        return {"ok": True, "approval": aid, "status": orch.store.get_task(tid).status}
    else:
        raise BadRequest(f"unknown action {action!r}")
    return {"ok": True, "status": orch.store.get_task(tid).status}


def directive(orch, body: dict) -> dict:
    if body.get("remove"):
        rows = orch.store.q("SELECT id FROM notes WHERE id=? AND kind='directive'", (body.get("id"),))
        if not rows:
            raise KeyError(body.get("id"))
        orch.store.deactivate_note(body["id"])
        orch.store.event("directive_removed", None, _by(orch), id=body["id"])
        return {"ok": True, "removed": body["id"]}
    text = str(body.get("text") or "").strip()
    if not text:
        raise BadRequest("directive text is required")
    return {"ok": True, "id": orch.control.directive(text, _by(orch))}


def answer(orch, body: dict) -> dict:
    rows = orch.store.q("SELECT * FROM approvals WHERE id=?", (body.get("id"),))
    if not rows:
        raise KeyError(body.get("id"))
    if rows[0]["kind"] != "question":
        raise BadRequest("not a question")
    if rows[0]["status"] != "pending":
        raise BadRequest("this question was already answered")
    text = str(body.get("answer") or "").strip()
    if not text:
        raise BadRequest("an answer is required")
    return orch.control.answer(body["id"], text, _by(orch))


def add_memory(orch, body: dict) -> dict:
    text = str(body.get("text") or "").strip()
    dept = body.get("department") or None
    if not text:
        raise BadRequest("memory text is required")
    if dept and dept not in orch.registry.departments:
        raise BadRequest(f"unknown department {dept!r}")
    mid = orch.store.add_memory(dept, text, "human", "fact")
    return {"ok": True, "id": mid, "duplicate": mid is None}


def control(orch, body: dict) -> dict:
    act = body.get("action")
    if act == "pause":
        orch.control.pause(_by(orch), str(body.get("reason") or "paused from the dashboard"))
    elif act == "resume":
        orch.control.resume(_by(orch))
    else:
        raise BadRequest(f"unknown action {act!r}")
    paused, why = orch.control.paused()
    return {"ok": True, "paused": paused, "why": why}


# ---------------------------------------------------------------- HTTP
def make_server(orch, host: str = "127.0.0.1", port: int = 8765) -> tuple[ThreadingHTTPServer, str]:
    token = secrets.token_urlsafe(24)
    allowed_hosts = {"127.0.0.1", "localhost", "::1", "[::1]", host}
    any_host = host in ("0.0.0.0", "::", "")

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code: int, body, ctype: str = "application/json") -> None:
            if not isinstance(body, (bytes, bytearray)):
                body = json.dumps(body, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if ctype.startswith("text/html"):
                self.send_header("Content-Security-Policy", CSP)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self) -> bool:
            if any_host:
                return True
            h = (self.headers.get("Host") or "").strip()
            name = h.rsplit(":", 1)[0] if not h.startswith("[") else h.split("]")[0] + "]"
            return name in allowed_hosts

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, {"error": "bad host"})
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            routes = {
                "/api/state": lambda: state(orch),
                "/api/summary": lambda: orch.summary(),
                "/api/tasks": lambda: [t.__dict__ for t in orch.store.tasks()],
                "/api/org": lambda: org_tree(orch),
                "/api/timeseries": lambda: timeseries(orch),
                "/api/context": lambda: context_stats(orch),
                "/api/runs": lambda: runs(orch, q.get("active") == "1"),
                "/api/proposals": lambda: orch.store.q("SELECT * FROM proposals ORDER BY ts DESC"),
                "/api/human": lambda: human_inbox(orch),
                "/api/showcase": lambda: showcase(orch),
                "/api/quality": lambda: quality(orch),
                "/api/memory": lambda: memory_view(orch),
                "/api/events": lambda: orch.store.q("SELECT * FROM events WHERE (? IS NULL OR task_id=?) ORDER BY id DESC LIMIT 120",
                                                    (q.get("task"), q.get("task"))),
            }
            by_id = {"/api/task": lambda: task_detail(orch, q.get("id", "")),
                     "/api/department": lambda: department(orch, q.get("id", "")),
                     "/api/agent": lambda: agent_view(orch, q.get("id", "")),
                     "/api/diff": lambda: task_diff(orch, q.get("task", "")),
                     "/api/file": lambda: file_content(orch, q.get("path"))}
            try:
                if u.path in ("/", "/index.html"):
                    html = HTML_PATH.read_text().replace("__ORCH_TOKEN__", token)
                    return self._send(200, html.encode(), "text/html; charset=utf-8")
                if u.path in routes:
                    return self._send(200, routes[u.path]())
                if u.path in by_id:
                    d = by_id[u.path]()
                    return self._send(200 if d else 404, d if d else {"error": "not found"})
                if u.path == "/api/log":
                    row = orch.store.q("SELECT * FROM runs WHERE id=?", (q.get("run", "0"),))
                    if not row:
                        return self._send(404, {"error": "no run"})
                    row[0]["display"] = orch.registry.display(row[0]["agent"])
                    return self._send(200, {"run": row[0], "steps": parse_transcript(row[0]["log_path"])})
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:  # noqa: BLE001 - keep the dashboard responsive; report the failure
                return self._send(500, {"error": f"{type(e).__name__}: {e}"})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._host_ok():
                return self._send(403, {"error": "bad host"})
            if not secrets.compare_digest(self.headers.get("X-Orch-Token") or "", token):
                return self._send(403, {"error": "bad token"})
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict):
                    raise json.JSONDecodeError("object expected", "", 0)
            except json.JSONDecodeError:
                return self._send(400, {"error": "bad json"})
            u = urlparse(self.path).path
            try:
                if u == "/api/approve":
                    code, res = approve(orch, body)
                    return self._send(code, res)
                if u == "/api/proposal":
                    return self._send(200, orch.decide_proposal(body["id"], bool(body.get("accept")), _by(orch),
                                                                body.get("note", ""), body.get("department") or None))
                handlers = {"/api/control": control, "/api/task-action": task_action, "/api/directive": directive,
                            "/api/answer": answer, "/api/memory": add_memory}
                if u in handlers:
                    return self._send(200, handlers[u](orch, body))
            except KeyError as e:
                return self._send(404, {"error": f"unknown {e}"})
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:  # noqa: BLE001
                return self._send(500, {"error": f"{type(e).__name__}: {e}"})
            self._send(404, {"error": "not found"})

    srv = ThreadingHTTPServer((host, port), H)
    srv.daemon_threads = True
    return srv, token


def serve(orch, host: str = "127.0.0.1", port: int = 8765) -> None:
    srv, _ = make_server(orch, host, port)
    print(f"dashboard: http://{host}:{port}")
    srv.serve_forever()
