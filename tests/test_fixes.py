"""Regression tests for the QA audit findings (defect honesty, merged follow-ups, sandbox, budgets, proposals...)."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from orchestrator.providers.claude_cli import bwrap_prefix

from conftest import done, show, write

BE = "app/backend/app/service.py"


def add(o, **kw):
    base = dict(title="Build service", department="backend", milestone="M1", risk="medium", complexity=2, acceptance=["ok"])
    base.update(kw)
    return o.create_task(**base)


def test_defects_from_passing_attempt_stay_open_and_go_to_follow_up(org):
    o, mock = org
    mock.on(lambda c: c.purpose == "work" and c.department == "backend", lambda c: (write(c, BE), done())[1])
    mock.on(lambda c: c.purpose == "gate_qa", lambda c: {"decision": "PASS", "summary": "ok", "issues": [
        {"severity": "P3", "title": "Missing docstring", "detail": "d"}]})
    t = add(o)
    o.run(milestone=None, max_tasks=1)
    d = o.store.q("SELECT status FROM defects")
    assert [r["status"] for r in d] == ["open"]                     # not falsely "fixed"
    fu = [x for x in o.store.tasks() if x.title.startswith("Follow-up:")]
    assert len(fu) == 1 and "Missing docstring" in fu[0].description and fu[0].stage == o.store.get_task(t.id).stage


def test_review_and_security_findings_merge_into_one_follow_up(org):
    o, mock = org
    mock.on(lambda c: c.purpose == "work" and c.department == "backend",
            lambda c: (write(c, "app/backend/app/auth/session.py"), done())[1])   # path -> high risk
    mock.on(lambda c: c.purpose == "gate_review", lambda c: {"decision": "APPROVED_WITH_CHANGES", "summary": "s",
                                                             "issues": [{"severity": "P3", "title": "Rename var", "detail": "d"}]})
    mock.on(lambda c: c.purpose == "gate_security", lambda c: {"decision": "APPROVED_WITH_CHANGES", "summary": "s",
                                                               "issues": [{"severity": "P2", "title": "Add rate limit", "detail": "d"}]})
    add(o, title="Sessions")
    o.run(max_tasks=1)
    fu = [x for x in o.store.tasks() if x.title.startswith("Follow-up:")]
    assert len(fu) == 1
    assert "Rename var" in fu[0].description and "Add rate limit" in fu[0].description
    assert any(c.purpose == "gate_security" for c in mock.calls)


def test_risk_rules_use_paths_not_prose(org):
    o, mock = org
    mock.on(lambda c: c.purpose == "work", lambda c: (write(c, BE), done())[1])
    add(o, title="Track crypto token mentions", risk="low")
    o.run(max_tasks=1)
    assert not any(c.purpose == "gate_security" for c in mock.calls)
    review = [c for c in mock.calls if c.purpose == "gate_review"][0]
    assert review.model == "mock-standard"                           # medium risk -> standard reviewer


def test_live_runs_and_context_stats_recorded(org):
    o, mock = org
    mock.on(lambda c: c.purpose == "work", lambda c: (write(c, BE), done())[1])
    t = add(o)
    o.run(max_tasks=1)
    runs = o.store.q("SELECT * FROM runs WHERE task_id=?", (t.id,))
    assert runs and all(r["status"] == "ok" and r["ended"] for r in runs)
    assert all(r["log_path"].startswith(str(o.state_dir / "logs" / t.id) + "/") for r in runs)
    assert o.store.q("SELECT MIN(prompt_chars) m FROM usage")[0]["m"] > 100
    assert mock.calls[0].sandbox_rw is not None or shutil.which("bwrap") is None


def test_parallel_calls_cannot_overshoot_department_budget(org):
    o, mock = org
    o.policy["budgets"]["estimate_usd"] = {"cheap": 0.5, "standard": 0.5, "strong": 0.5}
    o.registry.dept("backend").budget_usd = 0.6                      # room for one in-flight call only
    o.ex["max_parallel"] = 2
    import threading
    gate = threading.Event()

    def slow(c):
        gate.wait(2)
        write(c, f"app/backend/app/{c.task_id}.py")
        return done()
    mock.on(lambda c: c.purpose == "work", slow)
    add(o, title="one", risk="low", result={"paths": ["app/backend/app/one"]})
    add(o, title="two", risk="low", result={"paths": ["app/backend/app/two"]})   # disjoint -> parallel
    threading.Timer(0.5, gate.set).start()
    o.run(max_tasks=2)
    st = sorted(t.status for t in o.store.tasks(department="backend"))
    assert "blocked" in st


def test_proposal_accept_creates_task_and_reject_does_not(org):
    o, _ = org
    p1 = o.store.add_proposal("research", None, {"title": "Use Jetstream for Bluesky", "problem": "p", "recommendation": "r"})
    p2 = o.store.add_proposal("research", None, {"title": "Rewrite in Go", "problem": "p", "recommendation": "r"})
    a = o.decide_proposal(p1, True, "human:test", department="backend")
    r = o.decide_proposal(p2, False, "human:test")
    assert a["status"] == "accepted" and o.store.get_task(a["task_created"]).department == "backend"
    assert r["status"] == "rejected" and not r["task_created"]


def test_board_writes_department_history_and_board(org):
    o, mock = org
    mock.on(lambda c: c.purpose == "work", lambda c: (write(c, BE), done("made service"))[1])
    add(o)
    o.run()
    hist = show(o, "integration", ".ai-org/departments/backend/HISTORY.md")
    board = show(o, "integration", ".ai-org/departments/backend/BOARD.md")
    assert "Build service" in hist and "made service" in hist
    assert "# Backend Development" in board


def test_context_cache_is_content_addressed(org):
    o, _ = org
    (o.repo / ".ai-org/spec/PROJECT_REQUIREMENTS.md").write_text("REQ-001 health endpoint\n")
    t = add(o, title="health endpoint")
    o.ctx.build(t, o.repo, [])
    misses = o.ctx.misses
    o.ctx.build(t, o.repo, [])
    assert o.ctx.misses == misses and o.ctx.hits > 0


@pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap not installed")
def test_sandbox_confines_writes_to_worktree(tmp_path):
    wt = tmp_path / "wt"; wt.mkdir()
    outside = Path(__file__).parent / ".sandbox_probe.txt"   # outside /tmp (the sandbox's private tmpfs)
    outside.unlink(missing_ok=True)
    script = f"open('inside.txt','w').write('a'); open({str(outside)!r},'w').write('b')"
    p = subprocess.run([*bwrap_prefix(wt, []), "python3", "-c", script], cwd=wt, capture_output=True, text=True)
    if "setgroups" in p.stderr or "userns" in p.stderr.lower() or "Operation not permitted" in p.stderr:
        pytest.skip("user namespaces unavailable here")
    assert (wt / "inside.txt").exists()
    assert not outside.exists() and p.returncode != 0 and "Read-only file system" in p.stderr


def test_restart_during_gates_resumes_gates_without_redoing_work(org):
    o, mock = org
    mock.on(lambda c: c.purpose == "work", lambda c: (write(c, BE), done())[1])
    t = add(o)
    # simulate: work done + committed, process died while gates ran
    t.branch = f"dept/backend/{t.id}"
    wt = o.git.worktree(t.id, t.branch)
    (wt / BE).parent.mkdir(parents=True, exist_ok=True); (wt / BE).write_text("done\n")
    t.attempts = 1
    t.result["work_sha"] = o.git.commit_all(wt, "work", "dev")
    o.store.save_task(t)
    o.store.set_status(t, "review")
    (wt / "quality").mkdir(exist_ok=True); (wt / ".ai-org/quality/half-written.md").write_text("partial")
    from orchestrator.core.engine import Orchestrator
    o2 = Orchestrator(o.repo, provider=mock, policy=o.policy); o2.log = lambda m: None
    o2.run()
    t2 = o2.store.get_task(t.id)
    assert t2.status == "completed" and t2.attempts == 1
    assert not [c for c in mock.calls if c.purpose == "work"]           # agent work not repeated
    assert show(o2, "integration", BE) == "done"
    assert show(o2, "integration", ".ai-org/quality/half-written.md") == ""


@pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap not installed")
def test_sandbox_hides_secret_dirs(tmp_path):
    secret_dir = Path.home() / ".orch-test-secret"
    secret_dir.mkdir(exist_ok=True)
    (secret_dir / "key").write_text("TOPSECRET")
    wt = tmp_path / "wt"; wt.mkdir()
    try:
        p = subprocess.run([*bwrap_prefix(wt, ["!~/.orch-test-secret"]), "python3", "-c",
                            f"import os;print(os.listdir({str(secret_dir)!r}))"], cwd=wt, capture_output=True, text=True)
        if "setgroups" in p.stderr or "Operation not permitted" in p.stderr:
            pytest.skip("user namespaces unavailable here")
        assert p.stdout.strip() == "[]"                                   # directory exists but is empty
    finally:
        (secret_dir / "key").unlink(); secret_dir.rmdir()


def test_departments_get_secret_hiding_except_gh_scouts(org):
    o, _ = org
    o.sandbox_rw = ["~/.claude"]
    be = o.sandbox_for(o.registry.dept("backend"))
    ci = o.sandbox_for(o.registry.dept("competitive-intelligence"))
    assert "!~/.ssh" in be and "!~/.config/gh" in be
    assert "!~/.ssh" in ci and "!~/.config/gh" not in ci


def test_restart_does_not_charge_an_attempt(org):
    o, mock = org
    t = add(o)
    t.attempts = 2; o.store.save_task(t); o.store.set_status(t, "in_progress")
    o.recover()
    t = o.store.get_task(t.id)
    assert t.status == "assigned" and t.attempts == 1


@pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap not installed")
def test_department_checks_run_sandboxed(org):
    o, _ = org
    o.sandbox_rw = ["~/.cache"]
    outside = Path(__file__).parent / ".dept_check_probe"
    outside.unlink(missing_ok=True)
    o.policy["dept_tests"] = [{"department": "backend",
                               "command": f"echo hi > inside.txt; echo x > {outside} || echo BLOCKED"}]
    t = add(o); t.branch = f"dept/backend/{t.id}"; o.store.save_task(t)
    wt = o.git.worktree(t.id, t.branch)
    out = o.gates.gate_dept_tests(o.store.get_task(t.id), wt, 1)
    assert (wt / "inside.txt").exists() and not outside.exists() and "BLOCKED" in out.notes
    argv = o.gates.sandboxed("backend", "pytest -q", wt)
    assert argv[0] == "bwrap" and "/run/docker.sock" in " ".join(argv)
    assert "/run/docker.sock" not in " ".join(o.gates.sandboxed("backend", "docker run x", wt))


def test_accepted_proposal_from_non_code_department_goes_to_code_owner(org):
    o, _ = org
    pid = o.store.add_proposal("competitive-intelligence", None, {"title": "Reuse OSS: Apprise", "problem": "p",
                                                                  "recommendation": "r"})
    p = o.decide_proposal(pid, True, "human:You")
    t = o.store.get_task(p["task_created"])
    assert t.department == "backend" and t.complexity >= 4          # lead decomposes; other depts via requests


def test_rerouted_task_branch_is_renamed(org):
    o, mock = org
    mock.on(lambda c: c.purpose == "work",
            lambda c: (write(c, ".ai-org/shared/contracts/openapi.yaml", "openapi: 3.1.0\n"), done())[1])
    t = add(o, department="api", title="Contract update")
    t.branch = f"dept/backend/{t.id}"; o.store.save_task(t)
    o.git.worktree(t.id, t.branch)
    o.run()
    t = o.store.get_task(t.id)
    assert t.branch == f"dept/api/{t.id}" and t.status == "completed"
    assert not o.git.branch_exists(f"dept/backend/{t.id}")


def test_blocker_naming_other_departments_files_files_a_request(org):
    o, mock = org
    o.git.commit_system_files({"app/backend/alembic/versions/0004_x.py": "x\n"}, "seed")
    n = {"i": 0}

    def w(c):
        if c.department == "data-engineering":
            write(c, "app/backend/alembic/versions/0005_alerting.py", "rev = '0005'\n")
            return done()
        n["i"] += 1
        if n["i"] == 1:
            return {"status": "blocked", "summary": "need migration", "files_changed": [],
                    "blockers": ["alembic/ is outside backend's write scope, so migration 0005 must be installed by its owner"]}
        write(c, BE)
        return done()
    mock.on(lambda c: c.purpose == "work", w)
    t = add(o, title="Alerting pipeline")
    o.run()
    t = o.store.get_task(t.id)
    reqs = [x for x in o.store.tasks(department="data-engineering") if x.title.startswith("Unblock")]
    assert reqs and reqs[0].id in t.depends_on and t.status == "completed"


def test_failure_excerpts_pick_the_assertion_lines():
    from orchestrator.workflow.gates import failure_excerpts
    out = ("____ test_other ____\nE assert 1 == 2\n"
           "____ test_fanout ____\n\n    def test_fanout():\n>       assert len(r) == 2\n"
           "E       assert 0 == 2\nE        +  where 0 = len([])\ntests/x.py:42: AssertionError\n"
           "===== short test summary info =====\nFAILED tests/x.py::test_fanout\n")
    ex = failure_excerpts(out, ["tests/x.py::test_fanout"])
    assert "assert 0 == 2" in ex and "tests/x.py:42" in ex and "1 == 2" not in ex


def test_check_infra_flakes_are_recognised():
    from orchestrator.workflow.gates import infra_flake
    assert infra_flake("ConnectionResetError: [Errno 104] Connection reset by peer")
    assert infra_flake('FATAL:  the database system is starting up')
    assert not infra_flake("AssertionError: assert 0 == 2")
