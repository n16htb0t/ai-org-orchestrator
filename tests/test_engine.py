import json

import pytest

from orchestrator.core.errors import GateBypassError, SelfApprovalError
from orchestrator.core.models import AgentResult

from conftest import done, show, write

BE = "app/backend/app/service.py"


def is_work(dept=None):
    return lambda c: c.purpose == "work" and (dept is None or c.department == dept)


def add(o, **kw):
    base = dict(title="Build service", department="backend", milestone="M1", risk="medium", complexity=2,
                acceptance=["service exists"])
    base.update(kw)
    return o.create_task(**base)


def test_end_to_end_gated_integration(org):
    o, mock = org
    mock.on(is_work("backend"), lambda c: (write(c, BE), done("built service", [BE]))[1])
    t = add(o)
    o.run()
    t = o.store.get_task(t.id)
    assert t.status == "completed"
    assert show(o, "integration", BE) == "x = 1"
    gates = [(g["gate"], g["decision"]) for g in o.store.gate_records(t.id)]
    assert gates == [("dept_tests", "SKIPPED"), ("qa", "PASS"), ("review", "APPROVED"), ("security", "APPROVED")] or \
        gates[:3] == [("dept_tests", "SKIPPED"), ("qa", "PASS"), ("review", "APPROVED")]
    assert show(o, "main", BE) == ""                   # main untouched without human release
    idx = json.loads(show(o, "integration", ".ai-org/tasks/INDEX.json"))
    assert any(r["id"] == t.id and r["status"] == "completed" for r in idx)
    m = o.summary()
    assert m["project"]["progress_pct"] == 100 and m["cost"]["calls"] >= 3


def test_write_outside_workspace_is_reverted_and_returned_to_owner(org):
    o, mock = org
    calls = {"n": 0}

    def work(c):
        calls["n"] += 1
        write(c, BE)
        if calls["n"] == 1:
            write(c, "app/frontend/src/hack.ts", "evil")
            write(c, ".ai-org/config/policy.toml", "evil")
        return done()
    mock.on(is_work("backend"), work)
    t = add(o)
    o.run()
    t = o.store.get_task(t.id)
    assert t.status == "completed" and t.attempts == 2
    assert any("outside your department" in f for f in t.feedback)
    assert show(o, "integration", "app/frontend/src/hack.ts") == ""
    assert "evil" not in show(o, "integration", ".ai-org/config/policy.toml")
    assert o.store.q("SELECT 1 FROM events WHERE type='permission_violation'")


def test_qa_cannot_modify_implementation(org):
    o, mock = org
    mock.on(is_work("backend"), lambda c: (write(c, BE, "real = True\n"), done())[1])

    def qa(c):
        write(c, BE, "qa_silently_fixed = True\n")
        write(c, ".ai-org/quality/test-reports/r.md", "report")
        return {"decision": "PASS", "summary": "ok", "issues": []}
    mock.on(lambda c: c.purpose == "gate_qa", qa)
    t = add(o)
    o.run()
    assert o.store.get_task(t.id).status == "completed"
    assert show(o, "integration", BE) == "real = True"
    assert show(o, "integration", ".ai-org/quality/test-reports/r.md") == "report"


def test_review_rejection_returns_to_owner_with_feedback(org):
    o, mock = org
    mock.on(is_work("backend"), lambda c: (write(c, BE, f"v = {len(c.prompt)}\n"), done())[1])
    state = {"n": 0}

    def review(c):
        state["n"] += 1
        if state["n"] == 1:
            return {"decision": "REJECTED", "summary": "missing error handling", "issues": [
                {"severity": "P1", "title": "No error handling", "detail": "add it"}]}
        return {"decision": "APPROVED", "summary": "good", "issues": []}
    mock.on(lambda c: c.purpose == "gate_review", review)
    t = add(o, risk="low")
    o.run()
    t = o.store.get_task(t.id)
    assert t.status == "completed" and t.attempts == 2
    second = [c for c in mock.calls if c.purpose == "work"][1]
    assert "missing error handling" in second.prompt and second.department == "backend"


def test_qa_fail_records_defects_then_verifies_fix(org):
    o, mock = org
    mock.on(is_work("backend"), lambda c: (write(c, BE, f"v={len(c.prompt)}\n"), done())[1])
    n = {"i": 0}

    def qa(c):
        n["i"] += 1
        if n["i"] == 1:
            return {"decision": "FAIL", "summary": "broken", "issues": [
                {"severity": "P1", "title": "Crash on empty input", "detail": "trace", "steps": "call()", "expected": "ok",
                 "actual": "crash"}]}
        return {"decision": "PASS", "summary": "ok", "issues": []}
    mock.on(lambda c: c.purpose == "gate_qa", qa)
    t = add(o)
    o.run()
    d = o.store.q("SELECT * FROM defects")
    assert len(d) == 1 and d[0]["department"] == "backend" and d[0]["status"] == "fixed"
    assert o.store.get_task(t.id).status == "completed"


def test_integration_refuses_ungated_and_tampered_work(org):
    o, mock = org
    t = add(o)
    t.branch = f"dept/backend/{t.id}"
    wt = o.git.worktree(t.id, t.branch)
    (wt / BE).parent.mkdir(parents=True, exist_ok=True)
    (wt / BE).write_text("x\n")
    t.result["work_sha"] = o.git.commit_all(wt, "w", "dev")
    with pytest.raises(GateBypassError):
        o.integrate(t, wt, 1, "medium")
    for g in ("dept_tests", "qa", "review"):
        o.store.record_gate(t.id, 1, g, "x", "PASS", None)
    (wt / BE).write_text("changed after approval\n")
    o.git.commit_all(wt, "sneaky", "dev")
    with pytest.raises(GateBypassError, match="after gating"):
        o.integrate(t, wt, 1, "medium")
    assert show(o, "integration", BE) == ""


def test_self_approval_blocked(org):
    o, _ = org
    t = add(o, department="qa", title="QA strategy")
    qa = o.registry.dept("qa")
    with pytest.raises(SelfApprovalError):
        o.call_agent(t, qa.lead, qa, "gate_qa", "p", {}, o.repo)
    # gate on a QA-owned task is routed to an independent department
    assert o.gates._gate_dept("qa", t).id == "merger-integration"


def test_dependencies_and_parallelism(org):
    o, mock = org
    order = []

    def work(c):
        order.append(c.task_id)
        write(c, f"app/backend/app/{c.task_id}.py")
        return done()
    mock.on(is_work("backend"), work)
    a = add(o, title="A")
    b = add(o, title="B")
    c = add(o, title="C", depends_on=[a.id, b.id])
    o.run()
    assert all(o.store.get_task(x.id).status == "completed" for x in (a, b, c))
    assert order.index(c.id) > order.index(a.id) and order.index(c.id) > order.index(b.id)
    # C's branch was cut after A and B integrated, so it sees their files
    assert show(o, "integration", f"app/backend/app/{a.id}.py") == "x = 1"


def test_lead_decomposition_and_consolidation(org):
    o, mock = org
    mock.on(lambda c: c.purpose == "decompose", lambda c: {"summary": "split", "subtasks": [
        {"ref": "s1", "title": "User model", "description": "d", "agent": "database-engineer", "acceptance": ["a"]},
        {"ref": "s2", "title": "Auth service", "description": "d", "agent": "authn-engineer", "acceptance": ["a"],
         "depends_on": ["s1"]}]})
    mock.on(is_work("backend"), lambda c: (write(c, f"app/backend/app/{c.task_id}.py"), done())[1])
    parent = add(o, title="Authentication system", complexity=4)
    o.run()
    p = o.store.get_task(parent.id)
    kids = [o.store.get_task(k) for k in p.result["children"]]
    assert p.status == "completed" and len(kids) == 2
    assert kids[1].depends_on == [kids[0].id] and kids[1].agent == "authn-engineer"
    assert all(k.depth == p.depth + 1 for k in kids)


def test_blocked_request_creates_dependency_in_other_department(org):
    o, mock = org
    n = {"i": 0}

    def be(c):
        n["i"] += 1
        if n["i"] == 1:
            return {"status": "blocked", "summary": "need contract", "files_changed": [], "blockers": ["no API contract"],
                    "requests": [{"to_department": "api", "title": "Define posts API contract", "description": "openapi",
                                  "blocking": True}]}
        write(c, BE)
        return done()
    mock.on(is_work("backend"), be)
    mock.on(is_work("api"), lambda c: (write(c, ".ai-org/shared/contracts/openapi.yaml", "openapi: 3.1.0\n"), done())[1])
    t = add(o)
    o.run()
    t = o.store.get_task(t.id)
    api = [x for x in o.store.tasks(department="api")]
    assert len(api) == 1 and api[0].status == "completed" and api[0].id in t.depends_on
    assert t.status == "completed"


def test_transient_retry_and_failure_escalation(org):
    o, mock = org
    n = {"i": 0}

    def flaky(c):
        n["i"] += 1
        if n["i"] == 1:
            return AgentResult(False, {}, model=c.model, error="overloaded", error_class="transient")
        write(c, BE)
        return done()
    mock.on(is_work("backend"), flaky)
    t = add(o)
    o.run()
    assert o.store.get_task(t.id).status == "completed"
    assert o.store.q("SELECT COUNT(*) n FROM usage WHERE purpose='work'")[0]["n"] == 2

    mock.on(is_work("frontend"), lambda c: AgentResult(False, {}, model=c.model, error="bad", error_class="fatal"))
    f = add(o, department="frontend", title="UI")
    o.run()
    f = o.store.get_task(f.id)
    assert f.status == "failed" and f.attempts == 3                   # never silently completed
    assert o.store.q("SELECT 1 FROM messages WHERE kind='escalation' AND task_id=?", (f.id,))


def test_no_deliverable_is_not_completion(org):
    o, mock = org
    mock.on(is_work("backend"), lambda c: done("claimed done"))
    t = add(o)
    o.run()
    assert o.store.get_task(t.id).status == "failed"


def test_human_gate_for_critical_and_resume(org):
    o, mock = org
    mock.on(is_work("product"), lambda c: (write(c, ".ai-org/spec/PROJECT_VISION.md", "# Vision\n"), done())[1])
    t = add(o, department="product", title="Update vision", risk="low")
    o.run()
    t = o.store.get_task(t.id)
    assert t.status == "blocked"
    ap = o.store.q("SELECT * FROM approvals WHERE kind='gate' AND status='pending'")
    assert len(ap) == 1
    assert show(o, "integration", ".ai-org/spec/PROJECT_VISION.md") == ""
    o.store.decide_approval(ap[0]["id"], True, "human:test")
    o.run()
    assert o.store.get_task(t.id).status == "completed"
    assert show(o, "integration", ".ai-org/spec/PROJECT_VISION.md") == "# Vision"


def test_budget_exhaustion_blocks_and_approval_resumes(org):
    o, mock = org
    o.registry.dept("backend").budget_usd = 0.005
    o.ex["max_parallel"] = 1
    mock.on(is_work("backend"), lambda c: (write(c, f"app/backend/app/{c.task_id}.py"), done())[1])
    add(o, title="one", risk="low")
    add(o, title="two", risk="low")
    o.run()
    st = sorted(t.status for t in o.store.tasks(department="backend"))
    assert "blocked" in st
    ap = o.store.q("SELECT * FROM approvals WHERE kind='budget' AND status='pending'")
    assert ap and ap[0]["subject"] == "backend"
    o.registry.dept("backend").budget_usd = 1.0
    o.store.decide_approval(ap[0]["id"], True, "human:test")
    o.run()
    assert all(t.status == "completed" for t in o.store.tasks(department="backend"))


def test_recovery_after_restart(org):
    o, mock = org
    t = add(o)
    o.store.set_status(t, "in_progress")
    from orchestrator.core.engine import Orchestrator
    o2 = Orchestrator(o.repo, provider=mock, policy=o.policy)
    o2.log = lambda m: None
    mock.on(is_work("backend"), lambda c: (write(c, BE), done())[1])
    o2.run()
    assert o2.store.get_task(t.id).status == "completed"
    assert o2.store.q("SELECT 1 FROM events WHERE type='status' AND data LIKE '%recovered%'")


def test_duplicate_detection(org):
    o, _ = org
    assert add(o, title="Build service") is not None
    assert add(o, title="build   SERVICE!") is None


def test_context_is_bounded_and_task_specific(org):
    o, _ = org
    (o.repo / ".ai-org/spec/PROJECT_REQUIREMENTS.md").write_text("REQ-001 service health endpoint\n" + "filler\n" * 5000)
    t = add(o, title="Service health endpoint", description="expose health", feedback=["fix X"])
    ctx = o.ctx.build(t, o.repo, ["app/backend/**"])
    assert len(ctx) <= o.policy["context"]["max_context_chars"] + 80
    assert "PROJECT_REQUIREMENTS.md" in ctx and "fix X" in ctx and "app/backend/**" in ctx


def test_discovery_then_plan(org):
    o, mock = org

    def disc(c):
        for f in ("VISION", "REQUIREMENTS", "SCOPE", "ROADMAP", "ARCHITECTURE", "STATUS", "RISKS", "SUCCESS_CRITERIA"):
            write(c, f".ai-org/spec/PROJECT_{f}.md", f"# {f}\nM1 M2\n")
        r = done("spec written; milestones M1, M2")
        r["proposals"] = [{"title": "Open question: auto-track?", "problem": "?", "recommendation": "require approval"}]
        return r
    mock.on(lambda c: c.purpose == "work" and c.department == "product", disc)
    with pytest.raises(RuntimeError):
        o.plan(["M1"])
    o.set_preauth({"discovery"})
    t = o.discover()
    o.run()
    assert o.store.get_task(t.id).status == "completed"
    assert o.store.approved("vision", "PROJECT_VISION.md")
    assert "auto-track" in show(o, "integration", ".ai-org/vision-board/OPEN-QUESTIONS.md")
    mock.on(lambda c: c.purpose == "plan", lambda c: {"summary": "plan", "milestones": [{"id": "M1", "title": "F", "tasks": [
        {"ref": "a", "title": "API contract", "description": "d", "department": "api", "acceptance": ["x"], "risk": "medium", "complexity": 2},
        {"ref": "b", "title": "Service", "description": "d", "department": "backend", "acceptance": ["x"], "risk": "medium",
         "complexity": 2, "depends_on": ["a"]},
        {"ref": "c", "title": "Bogus", "description": "d", "department": "nope", "acceptance": ["x"], "risk": "low", "complexity": 1}]}]})
    created = o.plan(["M1"])
    assert [t.department for t in created] == ["api", "backend"]
    assert created[1].depends_on == [created[0].id]


def test_network_outage_waits_and_retries_without_charging_the_task(org):
    o, mock = org
    n = {"i": 0}
    waits = []

    def w(c):
        n["i"] += 1
        if n["i"] <= 2:
            return AgentResult(False, {}, model=c.model, error="success: API Error: Can't reach the API server (EAI_AGAIN)",
                               error_class="network")
        write(c, BE)
        return done()
    mock.on(is_work("backend"), w)
    o.wait_for_network = lambda max_sec, host="api.anthropic.com": waits.append(max_sec) or 1.0
    t = add(o)
    o.run()
    t = o.store.get_task(t.id)
    assert t.status == "completed" and t.attempts == 1 and len(waits) == 2
    assert len(o.store.q("SELECT 1 FROM events WHERE type='network_down'")) == 2


def test_claude_cli_classifies_offline_errors_as_network():
    from orchestrator.providers.claude_cli import is_network_error
    assert is_network_error("API Error: Can't reach the API server — check your internet or DNS (EAI_AGAIN)")
    assert is_network_error("getaddrinfo ENOTFOUND api.anthropic.com")
    assert not is_network_error("overloaded_error 529")


def test_request_to_wrong_department_is_rerouted_to_file_owner(org):
    o, mock = org
    n = {"i": 0}

    def be(c):
        n["i"] += 1
        if n["i"] == 1:
            return {"status": "blocked", "summary": "need contract", "files_changed": [], "blockers": ["contract"],
                    "requests": [{"to_department": "qa", "title": "Update .ai-org/shared/contracts/openapi.yaml",
                                  "description": "add /columns to .ai-org/shared/contracts/openapi.yaml", "blocking": True}]}
        write(c, BE)
        return done()
    mock.on(is_work("backend"), be)
    mock.on(is_work("api"), lambda c: (write(c, ".ai-org/shared/contracts/openapi.yaml", "openapi: 3.1.0\n"), done())[1])
    t = add(o)
    o.run()
    reqs = [x for x in o.store.tasks() if x.title.startswith("Update .ai-org/shared/contracts")]
    assert len(reqs) == 1 and reqs[0].department == "api" and reqs[0].status == "completed"
    assert o.store.get_task(t.id).status == "completed"
    assert o.store.q("SELECT 1 FROM events WHERE type='request_rerouted'")


def test_scheduler_parallelism_for_tasks_without_planned_paths(org):
    o, _ = org
    o.ex["max_parallel_per_department"] = 4
    a = add(o, title="Edit service", description="change app/backend/app/service.py")
    b = add(o, title="Edit other", description="change app/backend/app/other.py")
    c = add(o, title="Edit service again", description="touch app/backend/app/service.py too")
    assert o._can_start(b, [a])                    # different predicted files -> parallel
    assert not o._can_start(c, [a])                # same predicted file -> serialized
    x, y = add(o, title="Vague one"), add(o, title="Vague two")
    o.ex["parallel_unknown_footprint"] = False
    assert not o._can_start(y, [x])                # strict mode: unknown footprints serialized
    o.ex["parallel_unknown_footprint"] = True      # default: they run together
    assert o._can_start(y, [x])


def test_auto_parallelism_sized_to_machine_and_throttled_when_busy(org, monkeypatch):
    import orchestrator.core.engine as eng
    o, _ = org
    o.ex.update({"max_parallel": "auto", "max_parallel_per_department": "auto", "max_parallel_cap": 24,
                 "memory_per_agent_gb": 2.5, "adaptive_parallelism": True})
    monkeypatch.setattr(eng.os, "cpu_count", lambda: 16)
    monkeypatch.setattr(eng, "machine_memory_gb", lambda available=False: 8.0 if available else 61.0)
    o._par_limits = None
    assert o.parallel_limits() == (16, 8)                       # min(16 cpus, 61/2.5=24, cap 24)
    o.ex["agents_per_cpu"] = 1.5; o._par_limits = None
    assert o.parallel_limits() == (24, 12)                      # I/O-bound agents: 1.5 per core
    o.ex["agents_per_cpu"] = 1.0
    monkeypatch.setattr(eng, "machine_memory_gb", lambda available=False: 2.0 if available else 10.0)
    o._par_limits = None
    assert o.parallel_limits() == (4, 2)                        # memory-bound small machine
    monkeypatch.setattr(eng.os, "getloadavg", lambda: (40.0, 0, 0))
    assert "load" in o.machine_busy()                           # overloaded: don't start more agents
    monkeypatch.setattr(eng.os, "getloadavg", lambda: (1.0, 0, 0))
    assert "memory" in o.machine_busy()                         # 2 GB free < 3 GB minimum
    o.ex["adaptive_parallelism"] = False
    assert o.machine_busy() == ""


def test_stale_check_cleanup_spares_live_checks():
    import os
    from orchestrator.core.engine import _pid_alive
    assert _pid_alive(f"orchdb{os.getpid()}") and _pid_alive(f"orchdb{os.getpid()}r")
    assert _pid_alive(f"orchverify{os.getpid()}_default")
    assert not _pid_alive("orchdb999999999") and not _pid_alive("other")


def test_budgets_off_means_no_money_caps(org):
    o, mock = org
    o.policy["budgets"]["enabled"] = False
    o.policy["budgets"]["total_usd"] = 0.0001
    assert o.router.__class__(o.policy).route("standard", "work", 2).budget_usd == 0.0   # no per-call cap
    mock.on(is_work("backend"), lambda c: (write(c, BE), done())[1])
    t = add(o)
    o.run()
    assert o.store.get_task(t.id).status == "completed"             # never blocked on money


def test_syncing_with_integration_after_gating_is_not_tampering(org):
    o, mock = org
    t = add(o)
    t.branch = f"dept/backend/{t.id}"
    wt = o.git.worktree(t.id, t.branch)
    (wt / BE).parent.mkdir(parents=True, exist_ok=True)
    (wt / BE).write_text("x\n")
    t.result["work_sha"] = o.git.commit_all(wt, "w", "dev")
    for g in ("dept_tests", "qa", "review"):
        o.store.record_gate(t.id, 1, g, "x", "PASS", None)
    other = o.git.worktree("other", "dept/frontend/other")             # another task merges first
    (other / "app/frontend/src/x.ts").parent.mkdir(parents=True, exist_ok=True)
    (other / "app/frontend/src/x.ts").write_text("export {}\n")
    o.git.ff_integration(o.git.commit_all(other, "other", "dev"))
    ok, _ = o.git.sync_with_integration(wt)                             # the branch catches up after gating
    assert ok
    o.gates.verify_for_integration(t, wt, 1, "medium")                  # no GateBypassError


def test_integration_moving_further_after_sync_is_not_tampering(org):
    o, mock = org
    t = add(o)
    t.branch = f"dept/backend/{t.id}"
    wt = o.git.worktree(t.id, t.branch)
    (wt / BE).parent.mkdir(parents=True, exist_ok=True)
    (wt / BE).write_text("x\n")
    t.result["work_sha"] = o.git.commit_all(wt, "w", "dev")
    for g in ("dept_tests", "qa", "review"):
        o.store.record_gate(t.id, 1, g, "x", "PASS", None)
    other = o.git.worktree("other", "dept/frontend/other")
    f = other / "app/frontend/src/x.ts"; f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("a\n"); o.git.ff_integration(o.git.commit_all(other, "one", "dev"))
    assert o.git.sync_with_integration(wt)[0]                          # branch catches up
    f.write_text("b\n"); o.git.ff_integration(o.git.commit_all(other, "two", "dev"))   # integration moves on
    o.gates.verify_for_integration(t, wt, 1, "medium")                  # still not tampering
    (wt / BE).write_text("sneaky\n"); o.git.commit_all(wt, "sneaky", "dev")
    with pytest.raises(GateBypassError, match="after gating"):
        o.gates.verify_for_integration(t, wt, 1, "medium")             # own post-gate change still caught


def test_cancelled_dependency_no_longer_blocks_and_priority_flows_down(org):
    o, _ = org
    old = add(o, title="Superseded")
    t = add(o, title="Needs old", depends_on=[old.id])
    o.store.set_status(o.store.get_task(old.id), "cancelled")
    assert t.id in [x.id for x in o.ready()] and old.id not in o.store.get_task(t.id).depends_on
    base = add(o, title="Schema", priority=50)
    other = add(o, title="Unrelated", priority=10)
    add(o, title="Urgent API", priority=-6, depends_on=[base.id])
    ids = [x.id for x in o.ready()]
    assert ids.index(base.id) < ids.index(other.id)          # inherits the urgent dependent's priority
