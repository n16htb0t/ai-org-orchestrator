"""Human-in-the-loop, memory, skills, org design, supervision, conflicts, GitHub commands."""
import json
import time
from pathlib import Path

from orchestrator.core.models import AgentResult

from conftest import done, show, write

BE = "app/backend/app/service.py"


def add(o, **kw):
    base = dict(title="Build service", department="backend", milestone="M1", risk="medium", complexity=2, acceptance=["ok"])
    base.update(kw)
    return o.create_task(**base)


def work_ok(mock, path=BE):
    mock.on(lambda c: c.purpose == "work", lambda c: (write(c, path if path else f"app/backend/app/{c.task_id}.py"), done())[1])


def test_quota_limit_pauses_org_without_burning_attempts(org):
    o, mock = org
    n = {"i": 0}

    def w(c):
        n["i"] += 1
        if n["i"] == 1:
            return AgentResult(False, {}, model=c.model, error="You've hit your 5-hour limit · resets 3:50am", error_class="quota")
        write(c, BE)
        return done()
    mock.on(lambda c: c.purpose == "work", w)
    t = add(o)
    o.run()
    t = o.store.get_task(t.id)
    assert t.status == "assigned" and t.attempts == 0                    # parked, not failed, no attempt lost
    assert float(o.store.kv_get("pause_until")) > time.time()
    assert o.control.paused()[0]
    o.control.resume("human:test")
    o.run()
    assert o.store.get_task(t.id).status == "completed"


def test_human_stop_parks_task_and_retry_resumes(org):
    o, mock = org

    def w(c):
        o.control.stop(c.task_id, "human:test")                          # human hits Stop mid-run
        write(c, BE)
        return done()
    mock.on(lambda c: c.purpose == "work", w)
    t = add(o)
    o.run()
    assert o.store.get_task(t.id).status == "blocked"
    work_ok(mock)
    o.control.retry(t.id, "human:test")
    o.run()
    assert o.store.get_task(t.id).status == "completed"


def test_notes_and_directives_reach_agents(org):
    o, mock = org
    work_ok(mock)
    o.control.directive("Use structlog for all logging.", "human:You")
    t = add(o)
    o.control.note(t.id, "Endpoint must be paginated.", "human:You")
    o.run()
    call = next(c for c in mock.calls if c.purpose == "work")
    assert "Use structlog for all logging." in call.system_prompt
    assert "Endpoint must be paginated." in call.prompt and "highest priority" in call.prompt


def test_blocking_question_waits_for_answer_then_resumes(org):
    o, mock = org
    n = {"i": 0}

    def w(c):
        n["i"] += 1
        if n["i"] == 1:
            r = done("need decision"); r["questions"] = [{"question": "Auto-track AI terms?", "options": ["yes", "approval"],
                                                          "blocking": True}]
            return r
        write(c, BE)
        return done()
    mock.on(lambda c: c.purpose == "work", w)
    t = add(o)
    o.run()
    assert o.store.get_task(t.id).status == "blocked"
    q = o.store.q("SELECT id FROM approvals WHERE kind='question' AND status='pending'")[0]["id"]
    o.control.answer(q, "Wait for approval in the dashboard", "human:You")
    o.run()
    t2 = o.store.get_task(t.id)
    assert t2.status == "completed" and t2.attempts == 1
    second = [c for c in mock.calls if c.purpose == "work"][1]
    assert "Wait for approval in the dashboard" in second.prompt


def test_memory_learns_from_rejections_and_agent_learnings(org):
    o, mock = org
    n = {"i": 0}

    def w(c):
        write(c, BE, f"v={c.task_id}{len(mock.calls)}\n")
        r = done(); r["learnings"] = [{"text": "Settings load via pydantic-settings from env", "scope": "project"}]
        return r
    mock.on(lambda c: c.purpose == "work", w)

    def review(c):
        n["i"] += 1
        if n["i"] == 1:
            return {"decision": "REJECTED", "summary": "x", "issues": [{"severity": "P1", "title": "No input validation on query",
                                                                         "detail": "validate"}]}
        return {"decision": "APPROVED", "summary": "ok", "issues": []}
    mock.on(lambda c: c.purpose == "gate_review", review)
    add(o, title="Search service query endpoint")
    o.run()
    mem = o.store.q("SELECT department, source, text FROM memory")
    assert any(m["source"] == "gate" and "input validation" in m["text"] and m["department"] == "backend" for m in mem)
    assert any(m["source"] == "agent" and m["department"] is None for m in mem)
    add(o, title="Another query endpoint with validation of search input")
    o.run()
    last = [c for c in mock.calls if c.purpose == "work"][-1]
    assert "Team memory" in last.prompt and "input validation" in last.prompt
    assert "pydantic-settings" in show(o, "integration", ".ai-org/shared/knowledge-base/MEMORY.md")
    assert "input validation" in show(o, "integration", ".ai-org/departments/backend/LESSONS.md")


def test_merge_conflict_resolved_in_place_without_redoing_work(org):
    o, mock = org
    o.ex["max_parallel"] = 1
    a = add(o, title="A", result={"paths": ["x"]})
    b = add(o, title="B", result={"paths": ["y"]})
    mock.on(lambda c: c.purpose == "work", lambda c: (write(c, "app/backend/app/shared.py", f"owner={c.task_id}\n"), done())[1])
    # run A fully; prepare B's branch from the old integration so it conflicts later
    tb = o.store.get_task(b.id); tb.branch = f"dept/backend/{b.id}"; o.store.save_task(tb)
    wt_b = o.git.worktree(b.id, tb.branch)
    o.run_task(a.id)
    (wt_b / "app/backend/app").mkdir(parents=True, exist_ok=True)
    (wt_b / "app/backend/app/shared.py").write_text(f"owner={b.id}\n")
    resolved = {}

    def resolve(c):
        (c.cwd / "app/backend/app/shared.py").write_text(f"owner={a.id}+{b.id}\n")
        resolved["yes"] = True
        return {"status": "resolved", "summary": "kept both"}
    mock.on(lambda c: c.purpose == "resolve_conflict", resolve)
    tb = o.store.get_task(b.id)
    tb.attempts = 1; tb.result["work_sha"] = o.git.commit_all(wt_b, "B work", "dev"); tb.result["needs_sync"] = True
    o.store.save_task(tb); o.store.set_status(tb, "assigned")
    works_before = len([c for c in mock.calls if c.purpose == "work"])
    o.run()
    assert resolved and o.store.get_task(b.id).status == "completed"
    assert len([c for c in mock.calls if c.purpose == "work"]) == works_before     # B's work not redone
    assert show(o, "integration", "app/backend/app/shared.py") == f"owner={a.id}+{b.id}"


def test_path_overlap_scheduling():
    from orchestrator.core.engine import Orchestrator
    ov = Orchestrator._paths_overlap
    assert ov(["app/backend/app/models"], ["app/backend/app/models/post.py"])
    assert not ov(["app/backend/app/api"], ["app/backend/app/models"])
    assert not ov(["src/a"], ["src/ab"])


def test_qa_review_and_supervisor_gates(org):
    o, mock = org
    o.policy["gates"]["medium"] = ["dept_tests", "qa_review"]
    o.human["merge_approval"] = "supervisor"
    work_ok(mock)
    t = add(o)
    o.run()
    gates = [g["gate"] for g in o.store.gate_records(t.id)]
    assert gates == ["dept_tests", "qa_review", "supervisor"]
    sup = next(c for c in mock.calls if c.purpose == "gate_supervisor")
    assert sup.agent_id == "chief-integration" and sup.model == "mock-cheap"
    assert o.store.get_task(t.id).status == "completed"


def test_merge_approval_human_and_override(org):
    o, mock = org
    o.human["merge_approval"] = "human"
    work_ok(mock)
    mock.on(lambda c: c.purpose == "gate_review", lambda c: {"decision": "REJECTED", "summary": "style", "issues": []})
    t = add(o)
    o.ex["max_attempts"] = 1
    o.run()
    assert o.store.get_task(t.id).status == "failed"
    # the human is the supreme authority: override and retry -> merges despite the reviewer
    aid = o.store.request_approval("override", t.id, "force merge"); o.store.decide_approval(aid, True, "human:You")
    tt = o.store.get_task(t.id)
    wt = o.git.worktree(t.id, tt.branch)
    o.integrate(tt, wt, tt.attempts, "medium")
    assert o.store.get_task(t.id).status == "completed"
    assert any(g["gate"] == "override" for g in o.store.gate_records(t.id))


def test_lead_can_hire_specialist_and_it_persists(org):
    o, mock = org
    mock.on(lambda c: c.purpose == "decompose", lambda c: {"summary": "s", "hire": [
        {"id": "telethon-specialist", "title": "Telethon Collector Specialist", "focus": "Telegram MTProto collection"}],
        "subtasks": [{"ref": "a", "title": "Telegram collector", "description": "d", "agent": "telethon-specialist",
                      "acceptance": ["x"], "paths": ["app/backend/app/collectors/telegram.py"]},
                     {"ref": "b", "title": "Collector tests", "description": "d", "agent": "backend-testing",
                      "acceptance": ["y"], "paths": ["app/backend/tests/collectors"]}]})
    work_ok(mock, path=None)
    p = add(o, title="Telegram collection", complexity=4)
    o.run()
    assert "telethon-specialist" in o.registry.agents and o.registry.agents["telethon-specialist"].name
    assert "telethon-specialist" in (o.repo / ".ai-org/config/departments.toml").read_text()
    kids = o.store.get_task(p.id).result["children"]
    assert o.store.get_task(kids[0]).agent == "telethon-specialist"


def test_org_design_disable_and_add(org):
    o, _ = org
    text = o.org.apply({"summary": "s", "disable": [{"department": "ux-design", "reason": "CLI only"},
                                                    {"department": "qa", "reason": "nope"}],
                        "add_specialists": [{"department": "backend", "id": "reddit-specialist", "title": "Reddit API Specialist",
                                             "focus": "asyncpraw"}],
                        "add_departments": [{"id": "threat-intel", "name": "Threat Intelligence", "lead_title": "TI Lead",
                                             "specialists": [{"id": "cve-analyst", "title": "CVE Analyst"}],
                                             "write": ["app/backend/app/threatintel/**"], "reason": "M11"}]})
    from orchestrator.registry.registry import Registry
    r = Registry.load(o.repo / ".ai-org/config/departments.toml")
    assert "ux-design" not in r.departments and "qa" in r.departments          # protected department kept
    assert "reddit-specialist" in r.agents and "threat-intel" in r.departments
    assert "threat-intel" in show(o, "integration", ".ai-org/config/departments.toml")


def test_skills_listed_for_assigned_agents(org, tmp_path):
    o, mock = org
    sk = tmp_path / "fastapi-patterns"; sk.mkdir()
    (sk / "SKILL.md").write_text("---\nname: fastapi-patterns\ndescription: FastAPI conventions for routers and deps\n---\nUse APIRouter...\n")
    o.skills.add(str(sk))
    o.skills.global_ = ["fastapi-patterns"]
    work_ok(mock)
    add(o)
    o.run()
    call = next(c for c in mock.calls if c.purpose == "work")
    assert "fastapi-patterns: FastAPI conventions" in call.system_prompt
    assert ".ai-org/config/skills/fastapi-patterns/SKILL.md" in call.system_prompt


def test_watchdog_pauses_on_spend_spike_and_flags_slow_runs(org):
    o, _ = org
    o.watchdog.spend_15min = 0.5
    o.store.x("INSERT INTO usage(ts,task_id,agent,department,purpose,model,input_tokens,output_tokens,cache_read,cache_write,"
              "cost_usd,duration_sec,success) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (time.time(), "T-x", "a", "backend", "work", "m", 1, 1, 0, 0, 1.0, 1, 1))
    o.store.x("INSERT INTO runs(task_id,agent,department,purpose,model,started,status) VALUES(?,?,?,?,?,?,?)",
              ("T-x", "backend-architect", "backend", "work", "m", time.time() - 3600, "running"))
    fired = o.watchdog.tick(force=True)
    assert "spend_spike" in fired and "slow_run" in fired and o.control.paused()[0]
    assert json.loads(o.store.kv_get("watchdog_alerts"))


def test_github_owner_commands(org):
    o, mock = org
    o.human["handle"] = "@owner"
    t = add(o)
    t.result["pr_number"] = 7; o.store.save_task(t)
    posted = []
    o.prs.comment = lambda n, a, txt: posted.append((n, txt))
    assert o.prs.apply_command(7, "/hold") == 1 and o.prs.held(t.id)
    assert o.prs.apply_command(7, "/unhold") == 1 and not o.prs.held(t.id)
    assert o.prs.apply_command(7, "/note use asyncpg") == 1
    assert any("use asyncpg" in n["text"] for n in o.store.notes_for(t.id))
    assert o.prs.apply_command(99, "/hold") == 0                         # unknown PR ignored


def test_best_of_n_judge_can_pick_alternative(org):
    o, mock = org
    o.ex["best_of_n_risks"] = ["high"]
    mock.on(lambda c: c.purpose == "work", lambda c: (write(c, BE, f"impl={c.agent_id}\n"), done(f"by {c.agent_id}"))[1])
    mock.on(lambda c: c.purpose == "gate_compare", lambda c: {"decision": "REJECTED", "summary": "B is cleaner", "issues": []})
    t = add(o, risk="high")
    o.run()
    works = [c for c in mock.calls if c.purpose == "work"]
    assert len(works) == 2 and works[0].agent_id != works[1].agent_id
    t = o.store.get_task(t.id)
    assert t.status == "completed" and t.agent == works[1].agent_id
    assert show(o, "integration", BE) == f"impl={works[1].agent_id}"
    assert "-alt" not in o.git.run("branch", "--list")


def test_humans_roles_and_permissions(org):
    o, mock = org
    o.humans.append({"name": "Priya", "handle": "@priya", "roles": ["reviewer", "approver:milestone"]})
    o.humans.append({"name": "Sam", "handle": "@sam", "roles": ["observer"]})
    assert o.can("You", "override") and o.can(None, "release")                 # owner: everything
    assert o.can("priya", "approve") and o.can("@priya", "milestone") and not o.can("Priya", "override")
    assert not o.can("Priya", "release") and not o.can("sam", "approve") and not o.can("nobody", "approve")
    t = add(o)
    t.result["pr_number"] = 9; o.store.save_task(t)
    o.prs.comment = lambda *a: None
    assert o.prs.apply_command(9, "/hold", o.human_by("priya")) == 1
    assert any(e["actor"] == "human:Priya" for e in o.store.q("SELECT actor FROM events WHERE type='github_command'"))


def test_revert_merged_task_and_forecast(org):
    o, mock = org
    work_ok(mock)
    t = add(o)
    o.run()
    assert show(o, "integration", BE) == "x = 1"
    o.revert_task(t.id, "human:You", "wrong approach")
    assert show(o, "integration", BE) == ""
    t2 = o.store.get_task(t.id)
    assert t2.status == "assigned" and "wrong approach" in t2.feedback[-1]
    add(o, title="Another")
    f = o.forecast()
    assert f["open_tasks"] == 2 and f["est_cost_usd"] > 0


def test_ci_gate_skips_quickly_when_no_run_starts(org, monkeypatch):
    o, _ = org
    o.prs.enabled = True; o.prs._repo = "x/y"
    o.policy.setdefault("github", {})["ci_start_grace_sec"] = 0
    monkeypatch.setattr(o.prs, "api", lambda m, path, body=None: {"check_runs": []} if "check-runs" in path else {"total_count": 0})
    t0 = time.time()
    decision, why = o.prs.ci_status("abc123", timeout_sec=600, poll_sec=0.01)
    assert decision == "SKIPPED" and "no CI run started" in why and time.time() - t0 < 5


def test_not_needed_claim_verified_by_reviewer(org):
    o, mock = org
    mock.on(lambda c: c.purpose == "work", lambda c: {"status": "not_needed", "summary": "already renamed in T-1",
                                                      "files_changed": []})
    seen = {}

    def review(c):
        seen["prompt"] = c.prompt
        return {"decision": "APPROVED", "summary": "confirmed", "issues": []}
    mock.on(lambda c: c.purpose == "gate_review", review)
    t = add(o, title="Rename test file")
    o.run()
    t = o.store.get_task(t.id)
    assert t.status == "completed" and t.result.get("no_change") and t.attempts == 1
    assert "already renamed in T-1" in seen["prompt"]
    assert any(g["gate"] == "not_needed" for g in o.store.gate_records(t.id))
    # rejected claim goes back to the owner
    mock.on(lambda c: c.purpose == "gate_review", lambda c: {"decision": "REJECTED", "summary": "x",
                                                             "issues": [{"severity": "P2", "title": "file still old name", "detail": "d"}]})
    t2 = add(o, title="Another rename")
    o.ex["max_attempts"] = 1
    o.run()
    assert o.store.get_task(t2.id).status == "failed"


def test_milestone_run_includes_unscheduled_tasks_and_never_spins(org):
    o, mock = org
    work_ok(mock, path=None)
    a = add(o, title="M1 work", milestone="M1")
    b = add(o, title="Unscheduled follow-up", milestone=None)
    c = add(o, title="M2 work", milestone="M2")
    t0 = time.time()
    o.run(milestone="M1")
    assert time.time() - t0 < 30
    st = {x.id: o.store.get_task(x.id).status for x in (a, b, c)}
    assert st[a.id] == "completed" and st[b.id] == "completed" and st[c.id] == "assigned" or st[c.id] == "backlog"


def test_ci_gate_ignores_failures_already_on_integration(org, monkeypatch):
    o, _ = org
    o.prs.enabled = True; o.prs._repo = "x/y"
    calls = []

    def ci(sha, timeout_sec, poll_sec=20):
        calls.append(sha)
        return "FAIL", "backend: failure — tests broke\nlog..."
    monkeypatch.setattr(o.prs, "ci_status", ci)
    monkeypatch.setattr(o, "push_branch", lambda b: None)
    t = add(o)
    t.branch = f"dept/backend/{t.id}"; o.store.save_task(t)
    wt = o.git.worktree(t.id, t.branch)
    (wt / "app/backend").mkdir(parents=True, exist_ok=True); (wt / "app/backend/x.py").write_text("x=1\n")
    o.git.commit_all(wt, "work", "dev")
    out = o.gates.gate_ci(o.store.get_task(t.id), wt, 1)
    assert out.decision == "SKIPPED" and "pre-existing" in out.notes and len(calls) == 2
    monkeypatch.setattr(o.prs, "ci_status", lambda sha, timeout_sec, poll_sec=20:
                        ("FAIL", "backend: failure — mine") if sha != o.git.sha(o.git.int_ref) else ("PASS", "ok"))
    assert o.gates.gate_ci(o.store.get_task(t.id), wt, 1).decision == "FAIL"


def test_blocker_naming_an_open_task_becomes_a_dependency(org):
    o, mock = org
    other = add(o, title="Fix contract test paths", department="api")
    n = {"i": 0}

    def w(c):
        if c.department == "api":
            write(c, ".ai-org/shared/contracts/openapi.yaml", "openapi: 3.1.0\n")
            return done()
        n["i"] += 1
        if n["i"] == 1:
            return {"status": "blocked", "summary": "waiting", "files_changed": [],
                    "blockers": [f"tests reference old paths until {other.id} lands"]}
        write(c, BE)
        return done()
    mock.on(lambda c: c.purpose == "work", w)
    o.ex["max_parallel"] = 1
    t = add(o, title="CI job")
    o.store.set_status(o.store.get_task(other.id), "blocked")      # other not runnable yet
    o.run_task(t.id)
    t = o.store.get_task(t.id)
    assert other.id in t.depends_on and t.status == "backlog"


def test_not_needed_with_unmerged_branch_work_is_gated_and_merged(org):
    o, mock = org
    t = add(o, title="Migration")
    t.branch = f"dept/backend/{t.id}"; t.attempts = 1; o.store.save_task(t)
    wt = o.git.worktree(t.id, t.branch)
    (wt / BE).parent.mkdir(parents=True, exist_ok=True); (wt / BE).write_text("migration = 1\n")
    o.git.commit_all(wt, f"{t.id}: earlier attempt", "dev")                  # committed but never integrated
    mock.on(lambda c: c.purpose == "work", lambda c: {"status": "not_needed", "summary": "migration exists", "files_changed": []})
    o.run()
    assert o.store.get_task(t.id).status == "completed"
    assert show(o, "integration", BE) == "migration = 1"                       # actually merged


def test_dept_tests_charges_only_new_failures(org):
    o, _ = org
    script = ("python3 -c \"import os,sys; f=os.path.exists('app/backend/broken.flag'); "
              "print('FAILED tests/test_a.py::test_old - boom'); "
              "print('FAILED tests/test_b.py::test_new - boom') if f else None; sys.exit(1)\"")
    o.policy["dept_tests"] = [{"department": "backend", "command": script}]
    t = add(o)
    t.branch = f"dept/backend/{t.id}"; o.store.save_task(t)
    wt = o.git.worktree(t.id, t.branch)
    out = o.gates.gate_dept_tests(o.store.get_task(t.id), wt, 1)
    assert out.decision == "PASS" and "pre-existing" in out.notes                # test_old fails on integration too
    assert any(x.title.startswith("Fix failing tests on integration (backend)") for x in o.store.tasks())
    (wt / "app/backend").mkdir(parents=True, exist_ok=True); (wt / "app/backend/broken.flag").write_text("x")
    out = o.gates.gate_dept_tests(o.store.get_task(t.id), wt, 1)
    assert out.decision == "FAIL" and "tests/test_b.py::test_new" in out.notes   # new failure is charged
    o.gates.gate_dept_tests(o.store.get_task(t.id), wt, 1)
    assert len([x for x in o.store.tasks() if x.title.startswith("Fix failing tests")]) == 1


def test_ci_failure_in_other_departments_files_creates_fix_task_and_waits(org, monkeypatch):
    o, mock = org
    o.git.commit_system_files({"app/frontend/src/api/schema.d.ts": "export {}\n"}, "seed")
    o.prs.enabled = True; o.prs._repo = "x/y"
    log = "frontend: failure — check:api\n--- a/app/frontend/src/api/schema.d.ts\n+++ b/app/frontend/src/api/schema.d.ts"
    monkeypatch.setattr(o.prs, "ci_status", lambda sha, timeout_sec, poll_sec=20:
                        ("FAIL", log) if sha != o.git.sha(o.git.int_ref) else ("PASS", "ok"))
    monkeypatch.setattr(o, "push_branch", lambda b: None)
    o.policy["gates"]["medium"] = ["ci"]
    mock.on(lambda c: c.purpose == "work" and c.department == "devops",
            lambda c: (write(c, ".github/workflows/project-frontend.yml", "on: push\n"), done())[1])
    t = add(o, department="devops", title="Frontend CI job", risk="medium")
    o.human["merge_approval"] = "auto"; o.human["review_level"] = "critical"
    o.policy["risk_rules"] = []
    o.run_task(t.id)
    t = o.store.get_task(t.id)
    fix = [x for x in o.store.tasks(department="frontend") if x.title.startswith("Fix CI failures")]
    assert fix and fix[0].id in t.depends_on and t.status == "backlog" and t.attempts == 0
    assert "app/frontend/src/api/schema.d.ts" in fix[0].description


MIG = "app/backend/alembic/versions/0005_x.py"
MODELS = "app/backend/app/models/tables.py"


def test_mutual_blockers_are_bundled_and_merged_together(org):
    """Models (backend) and their migration (data-engineering) need each other: no deadlock, one combined merge."""
    o, mock = org
    models = add(o, title="ORM models for 0005")
    mig = add(o, title="Migration 0005", department="data-engineering")
    models.depends_on = [mig.id]; o.store.save_task(models)        # models wait for the migration ...
    seen = {}

    def w(c):
        if c.department == "data-engineering":
            write(c, MIG, "rev = '0005'\n")
            # ... and the migration agent says it needs the models first: waiting back would deadlock
            return {"status": "blocked", "summary": "alembic check needs the models", "files_changed": [],
                    "blockers": [f"land {models.id} first, alembic check fails without its models"]}
        seen["mig_in_backend_branch"] = (Path(c.cwd) / MIG).exists()
        write(c, MODELS, "class Post: ...\n")
        return done()
    mock.on(lambda c: c.purpose == "work", w)
    o.run()
    models, mig = o.store.get_task(models.id), o.store.get_task(mig.id)
    assert models.status == "completed" and mig.status == "completed"
    carrier = mig if mig.result.get("bundled") else models
    assert carrier.result.get("bundled")
    assert show(o, "integration", MIG) == "rev = '0005'" and show(o, "integration", MODELS) == "class Post: ..."
    assert any(e["type"] == "bundled" for e in o.store.q("SELECT type FROM events"))


def test_recovery_breaks_existing_dependency_cycles(org):
    o, mock = org
    a = add(o, title="Models")
    b = add(o, title="Migration", department="data-engineering", depth=2)
    a.depends_on = [b.id]; o.store.save_task(a)
    b.depends_on = [a.id]; o.store.save_task(b)
    assert o._find_cycle()
    o.recover()
    assert not o._find_cycle()
    b = o.store.get_task(b.id)
    assert b.result.get("bundled") == [a.id] and a.id not in b.depends_on       # deepest task carries the other


def test_lead_answers_technical_question_without_bothering_the_human(org):
    o, mock = org
    n = {"i": 0}

    def w(c):
        n["i"] += 1
        if n["i"] == 1:
            r = done("need a decision"); r["questions"] = [{"question": "Which test fixture library should I use?",
                                                            "blocking": True}]
            return r
        write(c, BE)
        return done()
    mock.on(lambda c: c.purpose == "work", w)
    mock.on(lambda c: c.purpose == "question_triage",
            lambda c: {"decision": "answer", "answer": "Use pytest fixtures in tests/conftest.py", "reason": "technical"})
    t = add(o)
    o.run()
    t = o.store.get_task(t.id)
    assert t.status == "completed" and t.attempts == 1                       # re-run with the answer, not charged
    assert not o.store.q("SELECT id FROM approvals WHERE kind='question'")   # nothing reached the human
    second = [c for c in mock.calls if c.purpose == "work"][1]
    assert "Use pytest fixtures in tests/conftest.py" in second.prompt
    triage = [c for c in mock.calls if c.purpose == "question_triage"][0]
    assert triage.agent_id == o.registry.dept("backend").lead.id


def test_owner_question_reaches_human_rewritten_with_context_and_recommendation(org):
    o, mock = org
    mock.on(lambda c: c.purpose == "work", lambda c: dict(done("x"), questions=[{"question": "auto-track?",
                                                                                 "blocking": True}]))
    mock.on(lambda c: c.purpose == "question_triage",
            lambda c: {"decision": "human", "reason": "product scope",
                       "question": "Should newly discovered trending terms be tracked automatically?",
                       "context": "The trend detector finds new terms; tracking them adds collection cost.",
                       "options": ["Track automatically", "Wait for approval in the dashboard"],
                       "recommendation": "Wait for approval: keeps cost and noise under control"})
    t = add(o)
    o.run()
    assert o.store.get_task(t.id).status == "blocked"
    row = o.store.q("SELECT detail FROM approvals WHERE kind='question' AND status='pending'")[0]
    d = json.loads(row["detail"])
    assert d["question"].startswith("Should newly discovered") and len(d["options"]) == 2
    assert d["recommendation"].startswith("Wait for approval") and "collection cost" in d["context"]


def test_carrier_runs_the_bundled_departments_checks(org):
    o, mock = org
    o.policy["dept_tests"] = [{"department": "data-engineering", "command": "echo DE-CHECK-RAN"}]
    models = add(o, title="ORM models for 0005")
    mig = add(o, title="Migration 0005", department="data-engineering")
    models.depends_on = [mig.id]; o.store.save_task(models)

    def w(c):
        if c.department == "data-engineering":
            write(c, MIG, "rev = '0005'\n")
            return {"status": "blocked", "summary": "needs models", "files_changed": [],
                    "blockers": [f"land {models.id} first"]}
        write(c, MODELS, "class Post: ...\n")
        return done()
    mock.on(lambda c: c.purpose == "work", w)
    o.run()
    assert o.store.get_task(models.id).status == "completed"
    g = [g for g in o.store.gate_records(models.id) if g["gate"] == "dept_tests"][-1]
    assert g["decision"] == "PASS" and "DE-CHECK-RAN" in g["notes"]       # backend carrier ran data-eng's check


def test_usage_limit_pause_ends_early_when_provider_answers(org):
    o, mock = org
    o.ex["quota_probe_min"] = 10
    o.control.pause_for_quota("You've hit your limit · resets 11pm")
    o.store.kv_set("quota_probe_at", "0")
    o.probe_provider = lambda: False
    assert o.control.paused()[0]                                  # still limited
    o.store.kv_set("quota_probe_at", "0")
    o.probe_provider = lambda: True
    assert o.control.paused() == (False, "")                      # provider answers: resume early
    assert o.store.q("SELECT 1 FROM events WHERE type='quota_resumed_early'")


def test_retrying_a_failed_subtask_reopens_its_parent(org):
    o, _ = org
    parent = add(o, title="Big feature")
    kid = add(o, title="Part 1", parent_id=parent.id, depth=1)
    o.store.set_status(o.store.get_task(parent.id), "delegated")
    o.store.set_status(o.store.get_task(kid.id), "failed")
    o.store.set_status(o.store.get_task(parent.id), "failed", reason="subtask failed")
    o.control.retry(kid.id, "human:You")
    assert o.store.get_task(parent.id).status == "delegated"


def test_bundle_carrier_may_edit_partner_department_files(org):
    o, mock = org
    mig = add(o, title="Migration", department="data-engineering")
    carrier = add(o, title="Models")
    o._bundle(carrier, [mig.id], "co-change")
    mig = o.store.get_task(mig.id); mig.depends_on = [carrier.id]; o.store.save_task(mig)

    n = {"i": 0}

    def w(c):
        n["i"] += 1
        write(c, MODELS, "class Post: ...\n")
        write(c, MIG, "rev = '0010'  # re-chained by the carrier\n")     # data-engineering's file
        if n["i"] == 1:
            write(c, ".ai-org/config/policy.toml", "evil")                # protected: still reverted
        return done()
    mock.on(lambda c: c.purpose == "work", w)
    o.run()
    assert o.store.get_task(carrier.id).status == "completed" and o.store.get_task(mig.id).status == "completed"
    assert "re-chained" in show(o, "integration", MIG)
    assert "evil" not in show(o, "integration", ".ai-org/config/policy.toml")


def test_failing_work_is_handed_to_a_dependent_in_another_department(org):
    o, mock = org
    mig = add(o, title="Migration 0010", department="data-engineering")
    models = add(o, title="Models for 0010", depends_on=[mig.id])

    def w(c):
        if c.department == "data-engineering":
            write(c, MIG, "rev = '0010'\n")
        else:
            write(c, MODELS, "class Post: ...\n")
        return done()
    mock.on(lambda c: c.purpose == "work", w)
    seen = {"de": 0}

    def qa(c):                                    # the migration alone fails QA; with the models it passes
        if c.task_id == mig.id and not o.store.get_task(mig.id).result.get("handed_to"):
            seen["de"] += 1
            return {"decision": "FAIL", "summary": "drift", "issues": [{"severity": "P1", "title": "model drift"}]}
        return {"decision": "PASS", "summary": "ok", "issues": []}
    mock.on(lambda c: c.purpose == "gate_qa", qa)
    o.run()
    assert o.store.get_task(mig.id).result.get("handed_to") == models.id
    assert o.store.get_task(models.id).status == "completed" and o.store.get_task(mig.id).status == "completed"
    assert show(o, "integration", MIG) == "rev = '0010'"
