"""Split layout (app/ + .ai-org/), legacy layout compatibility, local state dir and `orch migrate-layout`."""
import json
import sqlite3
from pathlib import Path

import pytest

from orchestrator.core.engine import Orchestrator
from orchestrator.core import layout as L
from orchestrator.core.layout import Layout, detect, home_state_dir, load_policy, project_id, state_dir
from orchestrator.core.migrate import map_path, migrate_layout, tokenize_glob
from orchestrator.gitops.git import Git
from orchestrator.permissions.permissions import PermissionManager
from orchestrator.providers.mock import MockProvider
from orchestrator.registry.registry import Registry
from orchestrator.scaffold.scaffold import folder_readmes, scaffold
from orchestrator.state.store import Store

from conftest import PLAN, done, make_policy, show, write

SPLIT, LEGACY = Layout(), Layout.legacy()


def legacy_policy():
    p = make_policy()
    p["project"]["source_root"] = "project-source"
    p["project"].pop("org_root")
    return p


def legacy_org(tmp_path, keep_state_in_repo=True):
    plan = tmp_path / "PLAN.md"
    plan.write_text(PLAN)
    repo = tmp_path / "legacy"
    scaffold(repo, plan, "Legacy", layout="legacy")
    Git(repo).init()
    if keep_state_in_repo:          # an existing legacy project keeps its state in <repo>/.orch until migrated
        (repo / ".orch").mkdir()
        Store(repo / ".orch" / "state.db").db.close()
    mock = MockProvider()
    o = Orchestrator(repo, provider=mock, policy=legacy_policy())
    o.log = lambda m: None
    return o, mock


# ------------------------------------------------------------------------------- tokens
def test_layout_tokens_split_and_legacy():
    assert SPLIT.tokens() == {"src": "app", "org": ".ai-org/", "spec": ".ai-org/spec/", "cfg": ".ai-org/config/"}
    assert LEGACY.tokens() == {"src": "project-source", "org": "", "spec": "", "cfg": "orchestration/"}
    assert SPLIT.expand("{org}departments/backend/**") == ".ai-org/departments/backend/**"
    assert LEGACY.expand("{org}departments/backend/**") == "departments/backend/**"
    assert SPLIT.expand("{spec}PROJECT_VISION.md") == ".ai-org/spec/PROJECT_VISION.md"
    assert LEGACY.expand("{spec}PROJECT_VISION.md") == "PROJECT_VISION.md"
    assert SPLIT.expand("cd {src}/backend && {cfg}x {task_id}") == "cd app/backend && .ai-org/config/x {task_id}"
    assert SPLIT.org("tasks/INDEX.json") == ".ai-org/tasks/INDEX.json" and LEGACY.org("tasks/INDEX.json") == "tasks/INDEX.json"
    assert SPLIT.cfg("policy.toml") == ".ai-org/config/policy.toml" and LEGACY.cfg("policy.toml") == "orchestration/policy.toml"
    # policy without org_root = legacy; packaged default = split
    assert Layout.from_policy({"project": {"source_root": "project-source"}}).is_legacy
    assert Layout.from_policy(make_policy()) == SPLIT


def test_registry_and_permissions_follow_the_layout():
    reg = Registry.load(layout=SPLIT)
    assert ".ai-org/departments/backend/**" in reg.dept("backend").write and "app/backend/**" in reg.dept("backend").write
    assert "app/infrastructure/**" in reg.dept("devops").write
    assert ".ai-org/spec/PROJECT_VISION.md" in reg.dept("product").write
    pm = PermissionManager(reg, SPLIT, "backend")
    assert pm.can_write("backend", "app/backend/app/main.py")
    assert pm.can_write("qa", ".ai-org/quality/test-reports/T-1.md")
    assert pm.can_write("backend", ".ai-org/departments/backend/README.md")      # own workspace README stays editable
    for dept in ("qa", "documentation", "product", "backend", "sre"):
        for path in (".ai-org/config/policy.toml", ".ai-org/tasks/INDEX.json", ".ai-org/quality/README.md",
                     ".ai-org/shared/README.md", ".ai-org/README.md",
                     ".ai-org/spec/README.md", ".ai-org/departments/README.md", ".ai-org/monitoring/README.md",
                     "app/README.md", ".ai-org/departments/backend/HISTORY.md"):
            assert not pm.can_write(dept, path), (dept, path)
    # nested folder READMEs belong to the department that owns the folder (e.g. an ADR index)
    assert pm.can_write("qa", ".ai-org/quality/test-reports/README.md")
    assert pm.can_write("architecture", ".ai-org/shared/approved-decisions/README.md")
    legacy = PermissionManager(Registry.load(src="project-source"), "project-source")
    assert legacy.can_write("backend", "project-source/backend/app/main.py")
    assert legacy.can_write("devops", "project-source/infrastructure/main.tf")
    assert not legacy.can_write("backend", "orchestration/policy.toml")
    assert "/.ai-org/config/**" in PermissionManager(reg, SPLIT).codeowners("@me")


def test_risk_rule_matches_vision_in_both_layouts(org):
    o, _ = org
    t = o.create_task(title="x", department="product", risk="low")
    assert o.gates.effective_risk(t, [".ai-org/spec/PROJECT_VISION.md"]) == "critical"
    assert o.gates.effective_risk(t, ["PROJECT_VISION.md"]) == "critical"
    assert o.gates.effective_risk(t, [".ai-org/spec/PROJECT_SCOPE.md"]) != "critical"


def test_migration_glob_mapping():
    assert tokenize_glob("departments/backend/**") == "{org}departments/backend/**"
    assert tokenize_glob("PROJECT_VISION.md") == "{spec}PROJECT_VISION.md"
    assert tokenize_glob("project-source/x/**") == "{src}/x/**"
    assert tokenize_glob("infrastructure/**") == "{src}/infrastructure/**"
    assert tokenize_glob("docs/**") == "{src}/docs/**"
    assert tokenize_glob("orchestration/skills/**") == "{cfg}skills/**"
    assert tokenize_glob("{src}/backend/**") == "{src}/backend/**"
    assert tokenize_glob(".github/workflows/project-*.yml") == ".github/workflows/project-*.yml"
    assert map_path("project-source/backend/a.py", "project-source") == "app/backend/a.py"
    assert map_path("PROJECT_VISION.md", "project-source") == ".ai-org/spec/PROJECT_VISION.md"
    assert map_path("orchestration/policy.toml", "project-source") == ".ai-org/config/policy.toml"
    assert map_path("infrastructure/main.tf", "project-source") == "app/infrastructure/main.tf"
    assert map_path("README.md", "project-source") == "README.md"


# ------------------------------------------------------------------------------- state dir + detection
def test_state_dir_outside_the_repo(tmp_path, orch_home):
    repo = tmp_path / "My Project"
    repo.mkdir()
    assert L.orch_home() == orch_home
    pid = project_id(repo)
    assert pid.startswith("my-project-") and len(pid.rsplit("-", 1)[1]) == 8
    assert state_dir(repo) == orch_home / "projects" / pid == home_state_dir(repo)
    assert project_id(tmp_path / "other" / "My Project") != pid           # hash of the absolute path
    (repo / ".orch").mkdir()
    (repo / ".orch" / "state.db").write_text("")
    assert state_dir(repo) == repo.resolve() / ".orch"                    # legacy state is kept until migrated
    home_state_dir(repo).mkdir(parents=True)
    (home_state_dir(repo) / "state.db").write_text("")
    assert state_dir(repo) == home_state_dir(repo)                        # new location wins once it has a db


def test_policy_detection_order(tmp_path):
    repo = tmp_path / "r"
    assert detect(repo) == SPLIT                                          # packaged default = split layout
    (repo / "orchestration").mkdir(parents=True)
    (repo / "orchestration/policy.toml").write_text('[project]\nsource_root = "project-source"\n')
    assert detect(repo) == LEGACY
    (repo / ".ai-org/config").mkdir(parents=True)
    (repo / ".ai-org/config/policy.toml").write_text('[project]\nsource_root = "app"\norg_root = ".ai-org"\n')
    assert detect(repo) == SPLIT and load_policy(repo)["project"]["org_root"] == ".ai-org"


def test_engine_state_goes_to_orch_home(org, orch_home):
    o, _ = org
    assert o.state_dir == home_state_dir(o.repo) and str(o.state_dir).startswith(str(orch_home))
    assert (o.state_dir / "state.db").exists() and not (o.repo / ".orch").exists()
    assert o.git.wt_root == o.state_dir / "worktrees"


# ------------------------------------------------------------------------------- scaffold
def test_fresh_scaffold_has_readmes_everywhere(org):
    o, _ = org
    r = o.repo
    folders = ["app", ".ai-org", ".ai-org/spec", ".ai-org/config", ".ai-org/config/skills", ".ai-org/departments",
               ".ai-org/tasks", ".ai-org/vision-board", ".ai-org/quality", ".ai-org/reviews", ".ai-org/shared",
               ".ai-org/integration", ".ai-org/monitoring"]
    folders += [f".ai-org/tasks/{s}" for s in ("backlog", "assigned", "in-progress", "blocked", "review", "rejected",
                                                "completed")]
    folders += [f".ai-org/quality/{q}" for q in ("test-plans", "test-cases", "automated-tests", "test-reports",
                                                  "defects", "release-gates")]
    folders += [f".ai-org/shared/{s}" for s in ("requirements", "contracts", "specifications", "approved-decisions",
                                                 "knowledge-base", "interfaces")]
    for f in folders:
        text = show(o, "main", f"{f}/README.md")
        assert text.startswith("# ") and 3 <= len(text.splitlines()) <= 12, f
        assert not (r / f / ".gitkeep").exists(), f
    assert "`backend`" in show(o, "main", ".ai-org/departments/README.md")          # department index
    assert (r / ".ai-org/config/policy.toml").exists() and (r / ".ai-org/config/skills").is_dir()
    assert (r / ".ai-org/shared/requirements/PLAN.md").exists() and (r / "app/infrastructure").is_dir()
    for old in ("orchestration", "project-source", "departments", "shared", "quality", "PROJECT_VISION.md"):
        assert not (r / old).exists(), old
    assert "app/" in (r / "README.md").read_text() and ".ai-org/" in (r / "README.md").read_text()
    assert set(folder_readmes(SPLIT)) >= {f"{f}/README.md" for f in folders}


def test_init_layout_option(tmp_path):
    from orchestrator import cli
    plan = tmp_path / "PLAN.md"
    plan.write_text(PLAN)
    assert cli.main(["init", str(plan), "--dest", str(tmp_path / "old"), "--name", "Old", "--layout", "legacy"]) == 0
    assert (tmp_path / "old/orchestration/policy.toml").exists() and (tmp_path / "old/PROJECT_VISION.md").exists() is False
    assert (tmp_path / "old/departments/backend/README.md").exists() and detect(tmp_path / "old").is_legacy
    assert cli.main(["init", str(plan), "--dest", str(tmp_path / "new"), "--name", "New"]) == 0
    assert (tmp_path / "new/.ai-org/config/policy.toml").exists() and not detect(tmp_path / "new").is_legacy


# ------------------------------------------------------------------------------- legacy end to end
def test_legacy_org_still_runs_end_to_end(tmp_path):
    o, mock = legacy_org(tmp_path)
    assert o.layout.is_legacy and o.state_dir == o.repo / ".orch"
    mock.on(lambda c: c.purpose == "work",
            lambda c: (write(c, "project-source/backend/app/svc.py"), done(files=["project-source/backend/app/svc.py"]))[1])
    mock.on(lambda c: c.purpose == "gate_qa",
            lambda c: (write(c, "quality/test-reports/r.md", "report"),
                       {"decision": "PASS", "summary": "ok", "criteria": [], "defects": []})[1])
    t = o.create_task(title="Service", department="backend", milestone="M1", acceptance=["works"], risk="medium")
    o.run()
    assert o.store.get_task(t.id).status == "completed"
    assert show(o, "integration", "project-source/backend/app/svc.py") == "x = 1"
    assert show(o, "integration", "quality/test-reports/r.md") == "report"
    assert json.loads(show(o, "integration", "tasks/INDEX.json"))[0]["id"] == t.id
    assert "history" in show(o, "integration", "departments/backend/HISTORY.md")
    assert (o.repo / ".orch/state.db").exists() and (o.repo / ".orch/worktrees").is_dir()


# ------------------------------------------------------------------------------- migrate-layout
def test_migrate_layout_legacy_repo_with_open_task_branch(tmp_path, orch_home):
    o, mock = legacy_org(tmp_path)
    repo = o.repo
    mock.on(lambda c: c.purpose == "work",
            lambda c: (write(c, f"project-source/backend/app/{c.task_id}.py"), done())[1])
    a = o.create_task(title="A", department="backend", milestone="M1", acceptance=["a"], risk="low")
    o.run_task(a.id)
    assert o.store.get_task(a.id).status == "completed"
    o.git.promote(o.git.integration, o.git.main)            # a release before the migration (main has history)
    # B: work committed on its branch, task waiting (assigned) when the migration happens
    b = o.create_task(title="B", department="backend", milestone="M1", acceptance=["b"], risk="low")
    tb = o.store.get_task(b.id); tb.branch = f"dept/backend/{b.id}"; o.store.save_task(tb)
    wt = o.git.worktree(b.id, tb.branch)
    (wt / "project-source/backend/app").mkdir(parents=True, exist_ok=True)
    (wt / "project-source/backend/app/b.py").write_text("b = 2\n")
    tb.attempts = 1; tb.result["work_sha"] = o.git.commit_all(wt, "B work", "dev"); o.store.save_task(tb)
    # integration moves on after B branched (another task + mirrors)
    c = o.create_task(title="C", department="backend", milestone="M1", acceptance=["c"], risk="low")
    o.run_task(c.id)
    o.board.sync()
    o.store.set_status(o.store.get_task(b.id), "assigned")
    (repo / "project-source/node_modules").mkdir(parents=True)                       # ignored leftovers move too
    (repo / "project-source/node_modules/x.js").write_text("x")
    (repo / ".gitignore").write_text((repo / ".gitignore").read_text())
    o.store.db.close()
    new_state = home_state_dir(repo)

    # a task in progress blocks the migration
    con = sqlite3.connect(repo / ".orch/state.db")
    con.execute("UPDATE tasks SET status='in_progress' WHERE id=?", (b.id,)); con.commit()
    out = []
    assert migrate_layout(repo, log=out.append) == 1 and any(b.id in l for l in out)
    con.execute("UPDATE tasks SET status='assigned' WHERE id=?", (b.id,)); con.commit(); con.close()

    out = []
    assert migrate_layout(repo, dry_run=True, log=out.append) == 0
    assert any("project-source/ -> app/" in l for l in out) and (repo / "orchestration").exists()

    assert migrate_layout(repo, log=out.append) == 0
    # main: everything moved, old dirs gone, configs rewritten
    for old in ("orchestration", "project-source", "departments", "tasks", "vision-board", "quality", "reviews",
                "shared", "integration", "monitoring", "infrastructure", ".orch"):
        assert not (repo / old).exists(), old
    assert (repo / ".ai-org/config/policy.toml").exists() and (repo / "app/README.md").exists()
    assert (repo / "app/node_modules/x.js").exists()
    assert (repo / ".ai-org/shared/requirements/PLAN.md").exists()
    pol = load_policy(repo)
    assert pol["project"]["source_root"] == "app" and pol["project"]["org_root"] == ".ai-org"
    assert '"{org}departments/backend/**"' in (repo / ".ai-org/config/departments.toml").read_text()
    assert "project-source" not in (repo / ".github/workflows/orch-tests.yml").read_text()
    assert ".ai-org/config/**" in (repo / ".github/CODEOWNERS").read_text()
    log_msgs = o.git.run("log", "--format=%s", "main")
    assert "chore: migrate to app/ + .ai-org/ layout" in log_msgs
    for branch in ("integration", tb.branch):
        tree = o.git.run("ls-tree", "-r", "--name-only", branch).splitlines()
        assert not [p for p in tree if p.split("/")[0] in ("project-source", "orchestration", "departments", "tasks")], branch
        assert ".ai-org/config/policy.toml" in tree and "app/README.md" in tree
    # state moved out of the repo; run transcripts point at the new place
    assert (new_state / "state.db").exists() and state_dir(repo) == new_state
    assert not o.git.run("worktree", "list", "--porcelain").count("worktree ") > 1

    # the engine runs the migrated repo and the open task merges cleanly
    mock2 = MockProvider()
    mock2.on(lambda c: c.purpose == "work", lambda c: (write(c, "app/backend/app/b_more.py", "m = 3\n"), done())[1])
    o2 = Orchestrator(repo, provider=mock2, policy=make_policy())
    o2.log = lambda m: None
    assert o2.layout == SPLIT and o2.state_dir == new_state
    runs = o2.store.q("SELECT log_path FROM runs")
    assert runs and all(r["log_path"].startswith(str(new_state)) for r in runs)
    o2.run()
    assert o2.store.get_task(b.id).status == "completed", o2.store.get_task(b.id).feedback
    assert not o2.store.q("SELECT 1 FROM integrations WHERE task_id=? AND result='conflict'", (b.id,))
    assert show(o2, "integration", "app/backend/app/b.py") == "b = 2"
    assert show(o2, "integration", f"app/backend/app/{a.id}.py") == "x = 1"
    assert show(o2, "integration", ".ai-org/tasks/INDEX.json") and not show(o2, "integration", "tasks/INDEX.json")
    # releasing integration -> main after the migration merges cleanly too
    o2.git.promote(o2.git.integration, o2.git.main)
    assert show(o2, "main", "app/backend/app/b.py") == "b = 2"
    # idempotent
    assert migrate_layout(repo, log=out.append) == 0


def test_stale_reference_tasks_after_migration(org):
    from orchestrator.core.migrate import stale_reference_tasks
    o, _ = org
    o.git.commit_system_files({"app/backend/conf.py": "ROOT = 'project-source/backend'\n",
                               ".ai-org/quality/test-reports/T-1.md": "ran in project-source/backend\n"}, "seed")
    ids = stale_reference_tasks(o)
    tasks = [o.store.get_task(i) for i in ids]
    assert [t.department for t in tasks] == ["backend"]                      # historical report ignored
    assert "app/backend/conf.py" in tasks[0].description and tasks[0].result["paths"] == ["app/backend/conf.py"]
    assert stale_reference_tasks(o) == []                                    # idempotent (duplicate detection)
