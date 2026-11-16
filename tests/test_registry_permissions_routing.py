import subprocess

import pytest
import tomllib
from pathlib import Path

from orchestrator.core.engine import PKG
from orchestrator.permissions.permissions import PermissionManager, glob_to_regex
from orchestrator.registry.registry import Registry
from orchestrator.routing.router import ModelRouter

from conftest import make_policy

REG = Registry.load(src="project-source")
PM = PermissionManager(REG)


def test_registry_complete():
    assert len(REG.departments) == 19
    for d in ("product", "research", "architecture", "ux-design", "backend", "frontend", "api", "ai-engineering",
              "data-engineering", "merger-integration", "qa", "reviewer", "security", "devops", "sre",
              "documentation", "maintenance", "project-management"):
        assert d in REG.departments
    assert len(REG.dept("qa").specialists) == 30
    assert REG.gate_department("qa").id == "qa"
    assert REG.gate_department("review").id == "reviewer"


def test_pick_agent():
    assert REG.pick_agent("backend", "authn-engineer").id == "authn-engineer"
    assert REG.pick_agent("backend", "cpo").department == "backend"          # foreign hint ignored
    assert REG.pick_agent("backend", None, "database migration engineer task").id == "db-migration-engineer"


def test_glob():
    assert glob_to_regex("a/**").match("a/b/c.py")
    assert glob_to_regex("a/**/x.py").match("a/x.py")
    assert not glob_to_regex("a/*").match("a/b/c")


def test_department_isolation():
    assert PM.can_write("backend", "project-source/backend/app/main.py")
    assert not PM.can_write("backend", "project-source/backend/alembic/versions/1.py")
    assert PM.can_write("data-engineering", "project-source/backend/alembic/versions/1.py")
    assert not PM.can_write("backend", "project-source/frontend/src/App.tsx")
    assert not PM.can_write("frontend", "project-source/backend/app/main.py")
    assert not PM.can_write("qa", "project-source/backend/app/main.py")
    assert PM.can_write("qa", "quality/test-reports/T-1.md")
    assert not PM.can_write("reviewer", "project-source/backend/app/main.py")
    for dept in REG.departments:
        assert not PM.can_write(dept, "orchestration/policy.toml")
        assert not PM.can_write(dept, "vision-board/DECISIONS.md")
        assert not PM.can_write(dept, ".github/workflows/orch-policy.yml")
        assert not PM.can_write(dept, f"departments/{dept}/HISTORY.md")
        assert not PM.can_write(dept, f"departments/{dept}/BOARD.md")
    assert PM.violations("backend", ["project-source/backend/a.py", "README.md"]) == ["README.md"]


def test_codeowners_lists_every_department():
    text = PM.codeowners("@me")
    for d in REG.departments.values():
        assert d.name in text


def test_routing():
    r = ModelRouter(make_policy())
    assert r.route("cheap", "work", 1).model == "mock-cheap"
    assert r.route("standard", "work", 5).tier == "strong"          # complexity escalation
    assert r.route("cheap", "work", 1, "gate_review").tier == "standard"      # low/medium-risk review
    assert r.route("cheap", "work", 1, "gate_review_high").tier == "strong"   # high/critical-risk review
    assert r.route("standard", "work", 2).fallback == "mock-cheap"
    assert r.downgrade(r.route("strong", "work", 1)).tier == "standard"
    assert r.assess_complexity("Fix typo in readme", "", []) == 1
    assert r.assess_complexity("Design auth architecture", "x" * 1300, ["a"] * 6) >= 4


@pytest.mark.parametrize("layout,src,org", [("split", "app", ".ai-org/"), ("legacy", "project-source", "")])
def test_ci_ownership_script(tmp_path, layout, src, org):
    """The CI check enforces ownership independently of the orchestrator."""
    from orchestrator.scaffold.scaffold import scaffold
    plan = tmp_path / "PLAN.md"; plan.write_text("# P\n")
    repo = tmp_path / "r"
    scaffold(repo, plan, "P", layout=layout)
    g = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=repo, check=True, capture_output=True)
    g("init", "-q", "-b", "integration"); g("add", "-A"); g("commit", "-qm", "init")
    g("update-ref", "refs/remotes/origin/integration", "HEAD")
    g("checkout", "-qb", "dept/backend/T-1")
    (repo / f"{src}/backend").mkdir(parents=True, exist_ok=True)
    (repo / f"{src}/backend/ok.py").write_text("x=1\n")
    g("add", "-A"); g("commit", "-qm", "ok")
    env = {"GITHUB_HEAD_REF": "dept/backend/T-1", "GITHUB_BASE_REF": "integration", "PATH": "/usr/bin:/bin"}
    run = lambda: subprocess.run(["python3", ".github/scripts/ownership_check.py"], cwd=repo, env=env, capture_output=True, text=True)
    assert run().returncode == 0
    (repo / f"{src}/frontend").mkdir(parents=True, exist_ok=True)
    (repo / f"{src}/frontend/bad.ts").write_text("x\n")
    g("add", "-A"); g("commit", "-qm", "bad")
    r = run()
    assert r.returncode == 1 and "bad.ts" in r.stdout
    if org:   # split layout: folder READMEs are governance, a department may not edit them
        g("checkout", "-qb", "dept/qa/T-2", "integration")
        (repo / f"{org}quality/README.md").write_text("hacked\n")
        g("add", "-A"); g("commit", "-qm", "readme")
        env["GITHUB_HEAD_REF"] = "dept/qa/T-2"
        r = run()
        assert r.returncode == 1 and "quality/README.md" in r.stdout


def test_default_code_owner_for_unclaimed_source_paths():
    pm = PermissionManager(REG, "project-source", "backend")
    assert pm.can_write("backend", "project-source/wordfreq/core.py")
    assert not pm.can_write("frontend", "project-source/wordfreq/core.py")
    assert not pm.can_write("backend", "project-source/frontend/src/App.tsx")       # claimed by frontend
    assert not pm.can_write("backend", "orchestration/policy.toml")
