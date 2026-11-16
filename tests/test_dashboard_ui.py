"""Dashboard API: every GET endpoint answers, writes need the page token, and human actions take effect."""
import json
import re
import threading
import urllib.error
import urllib.request

import pytest

from orchestrator.dashboard import server

from conftest import done, write


@pytest.fixture
def dash(org):
    o, mock = org

    def work(c):
        if "Research" in c.prompt and "market" in c.prompt.lower():
            write(c, "departments/research/market-sizing.md", "# Market sizing\n\n| Segment | Size |\n|---|---|\n| SMB | 3M |\n")
            return done("Sized the market", ["departments/research/market-sizing.md"])
        write(c, "project-source/backend/app/a.py", "def a():\n    return 1\n")
        return done("Built endpoint a", ["project-source/backend/app/a.py"])

    mock.on(lambda c: c.purpose == "work", work)
    o.create_task(title="Endpoint A", department="backend", milestone="M1", acceptance=["a"])
    o.create_task(title="Research market size", department="research", milestone="M1", acceptance=["report"],
                  description="Research market size for the product")
    o.run()
    srv, token = server.make_server(o, "127.0.0.1", 0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield o, f"http://127.0.0.1:{port}", token
    srv.shutdown()
    srv.server_close()


def get(base, path):
    try:
        with urllib.request.urlopen(base + path) as r:
            body = r.read()
            return r.status, (json.loads(body) if r.headers.get("Content-Type", "").startswith("application/json") else body.decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def post(base, path, body, token=None):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **({"X-Orch-Token": token} if token else {})})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def test_get_endpoints(dash):
    o, base, token = dash
    code, html = get(base, "/")
    assert code == 200 and token in html and "__ORCH_TOKEN__" not in html
    expect = {
        "/api/state": {"summary", "tasks", "runs", "inbox", "alerts", "paused", "events", "names", "directives", "human"},
        "/api/summary": {"project", "cost", "qa", "departments"},
        "/api/org": {"name", "human", "departments", "orchestrator"},
        "/api/timeseries": {"usage", "completed"},
        "/api/context": {"by_purpose", "prompt_cache_hit_rate", "context_reduction"},
        "/api/human": {"pending", "decided", "proposals"},
        "/api/showcase": {"items", "counts", "source_root"},
        "/api/quality": {"gates", "defects"},
        "/api/memory": {"memory", "directives", "skills", "departments"},
    }
    for path, keys in expect.items():
        code, data = get(base, path)
        assert code == 200, path
        assert keys <= set(data), (path, set(data))
    for path in ("/api/tasks", "/api/runs", "/api/runs?active=1", "/api/proposals", "/api/events"):
        code, data = get(base, path)
        assert code == 200 and isinstance(data, list), path

    state = get(base, "/api/state")[1]
    assert state["paused"] == {"paused": False, "why": ""}
    t = next(t for t in state["tasks"] if t["title"] == "Endpoint A")
    assert t["status"] == "completed" and t["has_work"] and "description" not in t   # light rows only

    assert get(base, f"/api/task?id={t['id']}")[0] == 200
    assert get(base, "/api/task?id=nope")[0] == 404
    assert get(base, "/api/department?id=backend")[0] == 200
    agent = t["agent"]
    code, a = get(base, f"/api/agent?id={agent}")
    assert code == 200 and a["agent"]["id"] == agent and a["tasks"]

    code, d = get(base, f"/api/diff?task={t['id']}")
    assert code == 200 and d["commits"] and "project-source/backend/app/a.py" in d["diff"]
    assert d["files"][0]["add"] >= 2

    sc = get(base, "/api/showcase")[1]
    cats = {i["category"] for i in sc["items"]}
    assert "code" in cats and "market" in cats
    rep = next(i for i in sc["items"] if i["category"] == "market")
    code, f = get(base, "/api/file?path=" + rep["docs"][0]["path"])
    assert code == 200 and f["content"].startswith("# Market sizing")
    assert get(base, "/api/file?path=departments/nope.md")[0] == 404


@pytest.mark.parametrize("path", ["../secret", "departments/../../etc/passwd", "/etc/passwd", "%2Fetc%2Fpasswd",
                                  "..%2F..%2Fetc%2Fpasswd", "C:%5Cwindows", ""])
def test_file_rejects_escapes(dash, path):
    _, base, _ = dash
    code, data = get(base, "/api/file?path=" + path)
    assert code == 400 and "error" in data


def test_post_requires_token(dash):
    o, base, token = dash
    for path in ("/api/control", "/api/task-action", "/api/directive", "/api/answer", "/api/memory", "/api/approve"):
        assert post(base, path, {"action": "pause"})[0] == 403
        assert post(base, path, {"action": "pause"}, token="wrong")[0] == 403
    assert o.store.kv_get("paused") in (None, "0")


def test_actions_take_effect(dash):
    o, base, token = dash
    # pause / resume the organization
    assert post(base, "/api/control", {"action": "pause"}, token)[0] == 200
    assert o.store.kv_get("paused") == "1" and get(base, "/api/state")[1]["paused"]["paused"]
    assert post(base, "/api/control", {"action": "resume"}, token)[1]["paused"] is False
    assert o.store.kv_get("paused") == "0"
    assert post(base, "/api/control", {"action": "explode"}, token)[0] == 400

    # stop parks a backlog task as blocked
    t = o.create_task(title="Later", department="backend", milestone="M2", acceptance=["x"])
    code, res = post(base, "/api/task-action", {"id": t.id, "action": "stop"}, token)
    assert code == 200 and o.store.get_task(t.id).status == "blocked"
    assert post(base, "/api/task-action", {"id": t.id, "action": "unblock"}, token)[1]["status"] == "assigned"

    # note on a task
    code, res = post(base, "/api/task-action", {"id": t.id, "action": "note", "text": "Use UTC timestamps", "restart": True}, token)
    assert code == 200 and [n["text"] for n in o.store.notes_for(t.id)] == ["Use UTC timestamps"]
    assert post(base, "/api/task-action", {"id": t.id, "action": "note", "text": " "}, token)[0] == 400
    assert post(base, "/api/task-action", {"id": "T-missing", "action": "stop"}, token)[0] == 404

    # override records an approved override and unblocks
    post(base, "/api/task-action", {"id": t.id, "action": "stop"}, token)
    code, res = post(base, "/api/task-action", {"id": t.id, "action": "override", "text": "ship it"}, token)
    assert code == 200 and o.store.approved("override", t.id) and o.store.get_task(t.id).status == "assigned"

    # cancel
    assert post(base, "/api/task-action", {"id": t.id, "action": "cancel"}, token)[1]["status"] == "cancelled"

    # directives add / remove
    code, res = post(base, "/api/directive", {"text": "Prefer boring technology"}, token)
    assert code == 200 and [d["text"] for d in o.store.directives()] == ["Prefer boring technology"]
    assert post(base, "/api/directive", {"id": res["id"], "remove": True}, token)[0] == 200
    assert o.store.directives() == []

    # answer an agent question
    aid = o.control.ask(t.id, "backend-lead", {"question": "Postgres or SQLite?", "options": ["Postgres", "SQLite"]})
    inbox = get(base, "/api/state")[1]["inbox"]["pending"]
    q = next(i for i in inbox if i["id"] == aid)
    assert q["question"]["options"] == ["Postgres", "SQLite"]
    code, res = post(base, "/api/answer", {"id": aid, "answer": "Postgres"}, token)
    assert code == 200 and res["status"] == "approved"
    assert not o.control.open_questions(t.id)
    assert any("Postgres" in n["text"] for n in o.store.notes_for(t.id))
    assert post(base, "/api/answer", {"id": aid, "answer": "again"}, token)[0] == 400

    # memory written by the human
    code, res = post(base, "/api/memory", {"text": "Customers are EU-only", "department": "backend"}, token)
    assert code == 200 and res["id"]
    m = get(base, "/api/memory")[1]["memory"]
    assert any(x["text"] == "Customers are EU-only" and x["source"] == "human" for x in m)
    assert post(base, "/api/memory", {"text": "x", "department": "nope"}, token)[0] == 400


def test_approve_release_and_org(dash, monkeypatch):
    o, base, token = dash
    aid = o.store.request_approval("release", "integration->main", "release")
    monkeypatch.setattr(o.prs, "release", lambda sha, version=None: f"v-{sha[:7]}")
    code, res = post(base, "/api/approve", {"id": aid, "approve": True}, token)
    assert code == 200 and res["released"] and res["release"].startswith("v-")
    assert o.git.run("show", "main:project-source/backend/app/a.py", check=False).startswith("def a")

    calls = []
    monkeypatch.setattr(o.org, "apply", lambda: calls.append(1) or "applied")
    org_id = o.store.request_approval("org", "departments.toml", "Add a specialist")
    code, res = post(base, "/api/approve", {"id": org_id, "approve": True}, token)
    assert code == 200 and calls == [1] and res["applied"] == "applied"

    monkeypatch.setattr(o.org, "apply", lambda: (_ for _ in ()).throw(RuntimeError("toml broken")))
    org2 = o.store.request_approval("org", "departments.toml#2", "x")
    code, res = post(base, "/api/approve", {"id": org2, "approve": True}, token)
    assert code == 500 and "toml broken" in res["error"]


def test_html_has_no_external_resources():
    html = server.HTML_PATH.read_text()
    assert not re.search(r"""(src|href)=["']https?://""", html)
    assert "@import" not in html
