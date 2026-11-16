from orchestrator.registry.registry import Registry

from conftest import done, show, write

BE = "project-source/backend/app/service.py"


def test_names_persist_when_departments_are_added(org):
    o, mock = org
    from orchestrator.core.engine import Orchestrator
    before = {a.id: a.name for a in o.registry.agents.values()}
    cfg = o.repo / "orchestration" / "departments.toml"
    cfg.write_text(cfg.read_text() + '\n[[department]]\nid="aaa-new"\nname="New"\nlead={id="aaa-lead",title="L"}\n'
                   'specialists=[{id="aaa-1",title="S"}]\nwrite=["new/**"]\n')
    o2 = Orchestrator(o.repo, provider=mock, policy=o.policy)
    after = {a.id: a.name for a in o2.registry.agents.values()}
    assert all(after[k] == v for k, v in before.items())
    assert len(set(after.values())) == len(after)


def test_agent_names_unique_stable_and_overridable(tmp_path):
    r1, r2 = Registry.load(), Registry.load()
    names = [a.name for a in r1.agents.values()]
    assert len(names) == len(set(names)) == 189 and all(names)
    assert {a.id: a.name for a in r1.agents.values()} == {a.id: a.name for a in r2.agents.values()}
    assert r1.agents["backend-architect"].display.endswith("· Backend Architect")
    cfg = tmp_path / "d.toml"
    cfg.write_text('[[department]]\nid="x"\nname="X"\nlead={id="x-lead",title="Lead",name="Zelda"}\n'
                   'specialists=[{id="x-a",title="A"}]\nwrite=["x/**"]\n')
    r = Registry.load(cfg)
    assert r.agents["x-lead"].name == "Zelda" and r.agents["x-a"].name and r.agents["x-a"].name != "Zelda"


def test_named_agent_in_prompt_and_commit(org):
    o, mock = org
    mock.on(lambda c: c.purpose == "work", lambda c: (write(c, BE), done())[1])
    t = o.create_task(title="Svc", department="backend", milestone="M1", acceptance=["a"])
    o.run(max_tasks=1)
    call = next(c for c in mock.calls if c.purpose == "work")
    agent = o.registry.agents[call.agent_id]
    assert f"You are {agent.name}, the {agent.title}" in call.system_prompt
    log = o.git.run("log", "--format=%an", "refs/heads/integration", "--")
    assert agent.display in log


def test_human_review_level_routes_tasks_to_human_with_feedback(org):
    o, mock = org
    o.human["review_level"] = "medium"
    n = {"i": 0}

    def work(c):
        n["i"] += 1
        write(c, BE, f"v={n['i']}\n")
        return done()
    mock.on(lambda c: c.purpose == "work", work)
    t = o.create_task(title="Svc", department="backend", milestone="M1", acceptance=["a"], risk="medium")
    o.run(max_tasks=1)
    assert o.store.get_task(t.id).status == "blocked"
    ap = o.store.q("SELECT id FROM approvals WHERE kind='gate' AND status='pending'")[0]["id"]
    o.store.decide_approval(ap, False, "human:You", "Please add input validation")
    o.run(max_tasks=2)
    second = [c for c in mock.calls if c.purpose == "work"][1]
    assert "Please add input validation" in second.prompt and "Main Reviewer" in second.prompt
    ap2 = o.store.q("SELECT id FROM approvals WHERE kind='gate' AND status='pending'")[0]["id"]
    o.store.decide_approval(ap2, True, "human:You")
    o.run()
    assert o.store.get_task(t.id).status == "completed"
    assert show(o, "integration", BE) == "v=2"


def test_milestone_signoff_and_change_request_replans(org):
    o, mock = org
    o.store.request_approval("vision", "PROJECT_VISION.md"); o.store.x("UPDATE approvals SET status='approved' WHERE kind='vision'")
    mock.on(lambda c: c.purpose == "work", lambda c: (write(c, f"project-source/backend/app/{c.task_id}.py"), done())[1])
    o.create_task(title="A", department="backend", milestone="M1", acceptance=["a"])
    o.run(milestone="M1")
    ap = o.store.q("SELECT * FROM approvals WHERE kind='milestone' AND subject='M1' AND status='pending'")
    assert len(ap) == 1 and "1/1 tasks" in ap[0]["detail"]
    mock.on(lambda c: c.purpose == "plan", lambda c: {"summary": "fix", "milestones": [{"id": "M1", "title": "M1", "tasks": [
        {"ref": "x", "title": "Add pagination per reviewer", "description": "d", "department": "backend",
         "acceptance": ["paginated"], "risk": "low", "complexity": 2}]}]})
    o.store.decide_approval(ap[0]["id"], False, "human:You", "Feed needs pagination")
    o.run(milestone="M1")
    plan_call = [c for c in mock.calls if c.purpose == "plan"][-1]
    assert "Feed needs pagination" in plan_call.prompt
    assert any(t.title == "Add pagination per reviewer" and t.status == "completed" for t in o.store.tasks())
    assert o.store.q("SELECT 1 FROM approvals WHERE kind='milestone' AND subject='M1' AND status='pending'")
    assert o.milestone_review("M1") == "pending"


def test_scout_department_produces_proposals_with_readonly_gh(org):
    o, mock = org

    def scout(c):
        write(c, "shared/knowledge-base/competitors/LANDSCAPE.md", "| name | url |\n")
        write(c, "shared/knowledge-base/competitors/GAPS.md", "# gaps\n")
        r = done("scanned 10 projects")
        r["proposals"] = [{"title": "Competitor gap: saved searches", "problem": "p", "recommendation": "r",
                           "evidence": "https://github.com/x/y"},
                          {"title": "Reuse OSS: twscrape alt", "problem": "p", "recommendation": "r", "risks": "MIT"}]
        return r
    mock.on(lambda c: c.department == "competitive-intelligence" and c.purpose == "work", scout)
    t = o.scout("test")
    assert o.scout("test") is None                                       # idempotent per label
    o.run()
    call = next(c for c in mock.calls if c.department == "competitive-intelligence")
    assert "gh search repos" in call.bash_allow and "gh api" not in " ".join(call.bash_allow)
    assert "WebSearch" in call.tools and "untrusted DATA" in call.prompt
    assert o.store.get_task(t.id).status == "completed"
    props = o.store.q("SELECT title, status FROM proposals WHERE task_id=?", (t.id,))
    assert {p["title"] for p in props} == {"Competitor gap: saved searches", "Reuse OSS: twscrape alt"}
    assert all(p["status"] == "pending" for p in props)
    assert o.summary()["project"]["progress_pct"] == 0                   # scans don't count as delivery progress
