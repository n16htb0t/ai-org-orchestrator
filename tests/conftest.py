import copy
import tomllib
from pathlib import Path

import pytest

from orchestrator.core.engine import Orchestrator, PKG
from orchestrator.gitops.git import Git
from orchestrator.providers.mock import MockProvider
from orchestrator.scaffold.scaffold import scaffold

PLAN = "# Demo Plan\n\nA tiny demo service.\n\n## Milestones\n1. M1 Foundation\n"


def make_policy():
    p = tomllib.loads((PKG / "config" / "policy.toml").read_text())
    p = copy.deepcopy(p)
    p["routing"]["provider"] = "mock"
    p["dept_tests"] = []
    p["integration"] = {"command": ""}
    p["execution"]["backoff_base_sec"] = 0
    p["execution"]["max_parallel"] = 2
    p["budgets"]["enabled"] = True                         # budget tests exercise the caps; real default is off
    p["execution"]["adaptive_parallelism"] = False         # tests must not depend on this machine's load
    p["execution"]["quota_probe_min"] = 0                  # no early-resume probes unless a test asks for them
    p["github"] = {"push": False, "sync": False}
    p["execution"]["wait_for_human"] = False
    p["gates"]["medium"] = ["dept_tests", "qa", "review"]   # classic pipeline; new gates have their own tests
    p["human"]["merge_approval"] = "auto"
    return p


@pytest.fixture(autouse=True)
def orch_home(tmp_path, monkeypatch):
    """Local state (~/.orch/projects/...) goes to a temp dir: tests never touch the real ~/.orch."""
    home = tmp_path / "orch-home"
    monkeypatch.setenv("ORCH_HOME", str(home))
    return home


@pytest.fixture
def org(tmp_path):
    plan = tmp_path / "PLAN.md"
    plan.write_text(PLAN)
    repo = tmp_path / "org"
    scaffold(repo, plan, "Demo")
    Git(repo).init()
    mock = MockProvider()
    o = Orchestrator(repo, provider=mock, policy=make_policy())
    o.log = lambda m: None
    o.remove_stale_check_containers = lambda: None   # tests must never touch real docker containers
    return o, mock


def write(call, rel, text="x = 1\n"):
    f = Path(call.cwd) / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)


def done(summary="did it", files=()):
    return {"status": "done", "summary": summary, "files_changed": list(files), "tests_run": [], "proposals": [],
            "requests": [], "blockers": []}


def show(o, branch, path):
    return o.git.run("show", f"{branch}:{path}", check=False)
