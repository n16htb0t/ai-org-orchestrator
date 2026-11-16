"""Claude Code surface: the MCP stdio server and the human-oversight CLI commands."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from orchestrator import cli
from orchestrator.core.engine import Orchestrator
from orchestrator.orgdesign.designer import OrgDesigner

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def repo(org):
    """The fixture org repo, with its on-disk policy made test-safe (the CLI/MCP read orchestration/policy.toml)."""
    o, _ = org
    p = o.repo / ".ai-org" / "config" / "policy.toml"
    text = p.read_text()
    text = re.sub(r'(?m)^provider = "[^"]*"', 'provider = "mock"', text)
    text = re.sub(r"(?m)^sync = true", "sync = false", text)
    text = re.sub(r"(?m)^push = true", "push = false", text)
    text = re.sub(r"(?m)^wait_for_human = true", "wait_for_human = false", text)
    p.write_text(text)
    o.git.run("commit", "-q", "-am", "test policy")
    assert Orchestrator(o.repo).policy["routing"]["provider"] == "mock"
    return o


def task(o, title="Build service"):
    return o.create_task(title=title, department="backend", milestone="M1", risk="medium", complexity=2, acceptance=["ok"])


def run_cli(o, *argv):
    return cli.main(["-C", str(o.repo), *argv])


# ------------------------------------------------------------------ MCP server (real subprocess, stdio)
class MCP:
    def __init__(self, repo: Path):
        env = {**os.environ, "ORCH_REPO": str(repo), "PYTHONPATH": str(ROOT)}
        self.p = subprocess.Popen([sys.executable, "-m", "orchestrator", "mcp"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=ROOT)
        self.n = 0

    def send(self, method, params=None, notify=False):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            self.n += 1
            msg["id"] = self.n
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()
        if notify:
            return None
        line = self.p.stdout.readline()
        assert line, self.p.stderr.read()
        reply = json.loads(line)
        assert reply["id"] == self.n
        return reply

    def call(self, name, **args):
        r = self.send("tools/call", {"name": name, "arguments": args})["result"]
        return r, r["content"][0]["text"]

    def close(self):
        self.p.stdin.close()
        self.p.wait(timeout=20)
        self.p.stdout.close()
        self.p.stderr.close()


def test_mcp_server_protocol_and_tools(repo):
    o = repo
    m = MCP(o.repo)
    try:
        init = m.send("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                     "clientInfo": {"name": "test", "version": "0"}})["result"]
        assert init["protocolVersion"] == "2025-03-26"
        assert init["capabilities"] == {"tools": {}} and init["serverInfo"]["name"] == "orch"
        assert m.send("notifications/initialized", notify=True) is None
        assert m.send("ping")["result"] == {}

        tools = {t["name"]: t for t in m.send("tools/list")["result"]["tools"]}
        for name in ("orch_status", "orch_tasks", "orch_task", "orch_inbox", "orch_approve", "orch_request_changes",
                     "orch_answer", "orch_note", "orch_directive_add", "orch_pause", "orch_resume", "orch_stop",
                     "orch_retry", "orch_add_task", "orch_scout", "orch_memory_add", "orch_run_background"):
            assert name in tools and tools[name]["inputSchema"]["type"] == "object"
        assert tools["orch_add_task"]["inputSchema"]["required"] == ["title", "department"]

        r, text = m.call("orch_status")
        assert not r["isError"]
        st = json.loads(text)
        assert st["project"]["tasks_total"] == 0 and st["paused"] is False and st["background_run"] is None

        r, text = m.call("orch_add_task", title="Add health endpoint", department="backend",
                         acceptance=["GET /health returns 200"], milestone="M1")
        res = json.loads(text)
        assert not r["isError"] and res["created"]
        t = o.store.get_task(res["id"])
        assert t and t.department == "backend" and t.acceptance == ["GET /health returns 200"]
        assert o.store.q("SELECT 1 FROM events WHERE type='task_created' AND task_id=? AND actor LIKE 'human:%'", (t.id,)) or \
            o.store.q("SELECT 1 FROM events WHERE task_id=? AND actor LIKE 'human:%'", (t.id,))

        r, _ = m.call("orch_pause", reason="lunch")
        assert not r["isError"] and o.store.kv_get("paused") == "1" and o.control.paused()[0]

        r, text = m.call("orch_task", task_id=t.id)
        assert json.loads(text)["task"]["id"] == t.id
        r, text = m.call("orch_tasks", department="backend")
        assert [x["id"] for x in json.loads(text)] == [t.id]
        r, _ = m.call("orch_note", task_id=t.id, text="use FastAPI")
        assert o.store.notes_for(t.id)[0]["text"] == "use FastAPI"

        r, text = m.call("orch_task", task_id="T-nope")                  # tool errors are results, not crashes
        assert r["isError"] and "no such task" in text
        bad = m.send("tools/call", {"name": "orch_nope", "arguments": {}})
        assert bad["error"]["code"] == -32602
        assert m.send("bogus/method")["error"]["code"] == -32601

        r, _ = m.call("orch_resume")
        assert not o.control.paused()[0]
    finally:
        m.close()


def test_mcp_unknown_protocol_version_and_inprocess_handlers(repo, tmp_path):
    from orchestrator.mcp.server import Server
    s = Server(repo.repo)
    r = s.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}})
    assert r["result"]["protocolVersion"] == "2025-06-18"
    assert s.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    t = task(repo)
    aid = repo.control.ask(t.id, "backend-lead", {"question": "Postgres or SQLite?", "options": ["Postgres", "SQLite"]})
    inbox = json.loads(s.call("orch_inbox", {})["content"][0]["text"])
    assert inbox["questions"][0]["id"] == aid and inbox["questions"][0]["options"] == ["Postgres", "SQLite"]
    out = s.call("orch_answer", {"id": aid, "answer": "SQLite"})
    assert not out["isError"] and "SQLite" in repo.store.notes_for(t.id)[-1]["text"]
    s.call("orch_directive_add", {"text": "No new dependencies"})
    assert repo.store.directives()[0]["text"] == "No new dependencies"
    s.call("orch_memory_add", {"text": "API is versioned under /v1", "department": "backend"})
    assert repo.store.q("SELECT 1 FROM memory WHERE department='backend' AND text LIKE 'API is versioned%'")
    # background run guard: a live pid in run.pid refuses a second run
    s.state.mkdir(parents=True, exist_ok=True); (s.state / "run.pid").write_text(str(os.getpid()))
    out = s.call("orch_run_background", {})
    assert out["isError"] and "already active" in out["content"][0]["text"]
    (s.state / "run.pid").write_text("999999999")
    assert s._running_pid() is None


def test_mcp_stdout_is_protocol_only(repo):
    """Engine logs and stray prints must never reach stdout."""
    m = MCP(repo.repo)
    try:
        m.send("initialize", {"protocolVersion": "2025-06-18"})
        m.send("notifications/initialized", notify=True)
        task(repo)
        r, _ = m.call("orch_status")
        assert not r["isError"]
    finally:
        m.p.stdin.close()
        rest = m.p.stdout.read()
        m.p.wait(timeout=20)
        m.p.stdout.close(); m.p.stderr.close()
    for line in rest.splitlines():
        json.loads(line)


# ------------------------------------------------------------------ CLI
def test_cli_pause_resume_note_directive(repo, capsys):
    o = repo
    t = task(o)
    assert run_cli(o, "pause", "--reason", "review time") == 0
    assert o.control.paused()[0]
    assert o.store.q("SELECT 1 FROM events WHERE type='paused' AND actor='human:You'")
    assert run_cli(o, "resume") == 0 and not o.control.paused()[0]
    assert run_cli(o, "note", t.id, "Prefer small functions") == 0
    assert o.store.notes_for(t.id)[0]["text"] == "Prefer small functions"
    assert run_cli(o, "directive", "add", "Never log secrets") == 0
    d = o.store.directives()
    assert len(d) == 1 and d[0]["author"] == "human:You"
    capsys.readouterr()
    run_cli(o, "directive", "list")
    assert "Never log secrets" in capsys.readouterr().out
    assert run_cli(o, "directive", "remove", d[0]["id"]) == 0 and o.store.directives() == []
    assert run_cli(o, "stop", t.id) == 0 and o.store.get_task(t.id).status == "blocked"
    assert run_cli(o, "unblock", t.id) == 0 and o.store.get_task(t.id).status == "assigned"
    assert run_cli(o, "cancel", t.id) == 0 and o.store.get_task(t.id).status == "cancelled"


def test_cli_memory_and_questions_and_answer(repo, capsys):
    o = repo
    assert run_cli(o, "memory", "add", "Deploy target is Fly.io", "--department", "backend") == 0
    assert run_cli(o, "memory", "add", "Customer is a bank") == 0
    rows = o.store.q("SELECT * FROM memory WHERE active=1")
    assert {(r["department"], r["source"], r["kind"]) for r in rows} == {("backend", "human", "fact"), (None, "human", "fact")}
    capsys.readouterr()
    run_cli(o, "memory", "list")
    assert "Fly.io" in capsys.readouterr().out

    t = task(o)
    aid = o.control.ask(t.id, "backend-lead", {"question": "Which auth?", "options": ["JWT", "sessions"], "blocking": True})
    run_cli(o, "questions")
    out = capsys.readouterr().out
    assert aid in out and "JWT | sessions" in out and "BLOCKING" in out
    run_cli(o, "questions", "--json")
    assert json.loads(capsys.readouterr().out)[0]["options"] == ["JWT", "sessions"]
    assert run_cli(o, "answer", aid, "JWT") == 0
    assert o.store.q("SELECT status FROM approvals WHERE id=?", (aid,))[0]["status"] == "approved"
    assert "JWT" in o.store.notes_for(t.id)[-1]["text"]
    assert o.control.open_questions(t.id) == []


def test_cli_override(repo):
    o = repo
    t = task(o)
    o.store.set_status(t, "failed", actor="orchestrator")
    t = o.store.get_task(t.id); t.attempts = 3; o.store.save_task(t)
    assert run_cli(o, "override", t.id, "--reason", "I accept the risk") == 0
    t = o.store.get_task(t.id)
    assert t.status == "assigned" and t.attempts == 0
    apr = o.store.q("SELECT * FROM approvals WHERE kind='override' AND subject=?", (t.id,))[0]
    assert apr["status"] == "approved" and apr["decided_by"] == "human:You"


def test_cli_skill_add_list_assign(repo, tmp_path, capsys):
    o = repo
    src = tmp_path / "fastapi-patterns"
    src.mkdir()
    (src / "SKILL.md").write_text("---\nname: fastapi-patterns\ndescription: FastAPI conventions\n---\nUse routers.\n")
    assert run_cli(o, "skill", "add", str(src), "--department", "backend") == 0
    assert (o.repo / ".ai-org" / "config" / "skills" / "fastapi-patterns" / "SKILL.md").exists()
    o2 = Orchestrator(o.repo)
    assert "fastapi-patterns" in o2.registry.dept("backend").skills
    # committed on main and on integration
    assert "fastapi-patterns" in o.git.run("show", "main:.ai-org/config/departments.toml")
    assert "fastapi-patterns" in o.git.run("show", "integration:.ai-org/config/departments.toml")
    assert "Use routers" in o.git.run("show", "integration:.ai-org/config/skills/fastapi-patterns/SKILL.md")
    assert run_cli(o, "skill", "assign", "fastapi-patterns", "--department", "qa") == 0
    assert "fastapi-patterns" in Orchestrator(o.repo).registry.dept("qa").skills
    capsys.readouterr()
    run_cli(o, "skill", "list")
    out = capsys.readouterr().out
    assert "fastapi-patterns" in out and "backend" in out and "qa" in out
    assert run_cli(o, "skill", "assign", "nope", "--department", "qa") == 2


PROPOSAL = {"summary": "CLI-only project", "disable": [{"department": "ux-design", "reason": "no UI"}],
            "add_specialists": [], "add_departments": []}


def _stub_propose(self):
    self.o.store.kv_set("org_proposal", json.dumps(PROPOSAL))
    return self.o.store.request_approval("org", "departments.toml", self.describe(PROPOSAL))


def _set_auto_apply(o, value: bool):
    p = o.repo / ".ai-org" / "config" / "policy.toml"
    p.write_text(re.sub(r"(?m)^auto_apply = \w+", f"auto_apply = {str(value).lower()}", p.read_text()))


def test_cli_staff_auto_apply(repo, monkeypatch, capsys):
    o = repo
    monkeypatch.setattr(OrgDesigner, "propose", _stub_propose)
    _set_auto_apply(o, True)
    assert run_cli(o, "staff") == 0
    assert "auto-applied" in capsys.readouterr().out
    apr = o.store.q("SELECT * FROM approvals WHERE kind='org'")[0]
    assert apr["status"] == "approved" and apr["decided_by"] == "human:auto-apply (policy)"
    assert "ux-design" not in Orchestrator(o.repo).registry.departments or \
        not Orchestrator(o.repo).registry.departments["ux-design"].raw.get("enabled", True)


def test_cli_staff_needs_approval_then_approve_applies(repo, monkeypatch, capsys):
    o = repo
    monkeypatch.setattr(OrgDesigner, "propose", _stub_propose)
    _set_auto_apply(o, False)
    assert run_cli(o, "staff") == 0
    apr = o.store.q("SELECT * FROM approvals WHERE kind='org'")[0]
    assert apr["status"] == "pending" and apr["id"] in capsys.readouterr().out
    assert "enabled = false" not in (o.repo / ".ai-org" / "config" / "departments.toml").read_text()
    assert run_cli(o, "approve", apr["id"]) == 0
    assert "org design applied" in capsys.readouterr().out
    assert "enabled = false" in (o.repo / ".ai-org" / "config" / "departments.toml").read_text()


def test_cli_run_no_wait(repo, monkeypatch):
    seen = {}

    def fake_run(self, milestone=None, max_tasks=None):
        seen["wait"] = self.ex["wait_for_human"]
        return self.summary()
    monkeypatch.setattr(Orchestrator, "run", fake_run)
    p = repo.repo / ".ai-org" / "config" / "policy.toml"
    p.write_text(re.sub(r"(?m)^wait_for_human = \w+", "wait_for_human = true", p.read_text()))
    assert run_cli(repo, "run", "--no-wait") == 0 and seen["wait"] is False
    assert run_cli(repo, "run") == 0 and seen["wait"] is True


def test_claude_setup_writes_and_merges(repo, capsys):
    o = repo
    (o.repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
    o.git.run("add", ".mcp.json"); o.git.run("commit", "-q", "-m", "existing mcp config")
    assert run_cli(o, "claude-setup") == 0
    cfg = json.loads((o.repo / ".mcp.json").read_text())
    assert cfg["mcpServers"]["other"] == {"command": "x"}
    orch = cfg["mcpServers"]["orch"]
    assert orch["command"] == "python3" and orch["args"] == ["-m", "orchestrator", "-C", str(o.repo), "mcp"]
    assert Path(orch["env"]["PYTHONPATH"], "orchestrator", "cli.py").exists()
    md = (o.repo / ".claude" / "commands" / "orch.md").read_text()
    assert "orch_inbox" in md and "{repo}" not in md
    assert "chore(claude)" in o.git.run("log", "-1", "--format=%s", "main")
    assert o.git.run("status", "--porcelain") == ""
    capsys.readouterr()
    assert run_cli(o, "claude-setup", "--global") == 0
    out = capsys.readouterr().out
    assert "claude mcp add orch --scope user -e PYTHONPATH=" in out and " -- python3 -m orchestrator -C " in out
