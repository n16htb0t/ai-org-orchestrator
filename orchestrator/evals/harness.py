"""`orch eval`: benchmark the organization itself. Builds a bundled reference PLAN.md end to end in a throwaway org
(no GitHub, no human waits), then runs hidden acceptance tests the agents never saw. Records pass rate, cost, time,
calls, rework and gate rejections to a JSONL file so engine/prompt/policy changes can be compared over time."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SUITES = Path(__file__).parent / "suites"


def suites() -> list[str]:
    return sorted(p.name for p in SUITES.iterdir() if (p / "PLAN.md").exists())


def run_suite(name: str, provider=None, max_usd: float = 10.0, keep: bool = False,
              results_file: Path | None = None, policy_overrides: dict | None = None) -> dict:
    from ..core.engine import Orchestrator, load_policy
    from ..gitops.git import Git
    from ..scaffold.scaffold import scaffold
    suite = SUITES / name
    work = Path(tempfile.mkdtemp(prefix=f"orch-eval-{name}-"))
    repo = work / "org"
    t0 = time.time()
    scaffold(repo, suite / "PLAN.md", f"eval-{name}")
    Git(repo).init()
    policy = load_policy(repo)
    policy["human"].update({"milestone_signoff": False, "merge_approval": "auto", "review_level": "critical"})
    policy["execution"]["wait_for_human"] = False
    policy.setdefault("github", {}).update({"sync": False, "push": False, "ci_gate": False})
    policy["budgets"]["total_usd"] = max_usd
    policy.setdefault("org", {})["design_after_discovery"] = False
    for k, v in (policy_overrides or {}).items():
        policy.setdefault(k, {}).update(v) if isinstance(v, dict) else policy.__setitem__(k, v)
    o = Orchestrator(repo, provider=provider, policy=policy)
    o.log = lambda m: print(f"[eval {name}] {m}", flush=True)
    o.store.kv_set("project_name", f"eval-{name}")
    o.set_preauth({"discovery"})
    error = None
    try:
        o.discover()
        o.run(milestone="M0")
        if o.store.approved("vision", "PROJECT_VISION.md"):
            o.plan(["M1"])
            o.run(milestone="M1")
        else:
            error = "discovery did not complete"
    except Exception as e:  # an eval must always produce a record
        error = repr(e)
    # hidden acceptance tests on the integrated result
    src = repo / "project-source"
    o.git.run("checkout", "-q", "-f", o.git.integration, check=False)
    pkg = next((p.parent for p in src.rglob("core.py") if p.parent.name == name), src / name)
    hidden_dir = pkg.parent / "_hidden_tests"
    shutil.copytree(suite / "hidden_tests", hidden_dir, dirs_exist_ok=True)
    p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(hidden_dir)],
                       cwd=pkg.parent, capture_output=True, text=True, timeout=600)
    import re
    m_pass = re.search(r"(\d+) passed", p.stdout)
    m_fail = re.search(r"(\d+) failed", p.stdout)
    m_err = re.search(r"(\d+) error", p.stdout)
    passed = int(m_pass.group(1)) if m_pass else 0
    failed = (int(m_fail.group(1)) if m_fail else 0) + (int(m_err.group(1)) if m_err else 0)
    total = passed + failed
    s = o.summary()
    tasks = [t for t in o.store.tasks() if t.kind in ("work", "discovery")]
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "suite": name, "error": error,
           "hidden_passed": passed, "hidden_failed": failed, "hidden_total": total,
           "pass_rate": round(passed / total, 3) if total else 0.0,
           "duration_sec": round(time.time() - t0, 1), "cost_usd": s["cost"]["total_usd"], "calls": s["cost"]["calls"],
           "tokens": s["cost"]["tokens"], "tasks": len(tasks),
           "completed": sum(t.status == "completed" for t in tasks),
           "attempts": sum(t.attempts for t in tasks),
           "gate_rejections": len(o.store.q("SELECT 1 FROM gates WHERE decision IN ('FAIL','REJECTED')")),
           "rework_usd": s["cost"]["rework_usd"], "provider": policy["routing"].get("provider") if provider is None
           else type(provider).__name__,
           "workdir": str(work) if keep else None, "pytest_tail": p.stdout[-800:]}
    if results_file:
        results_file.parent.mkdir(parents=True, exist_ok=True)
        with open(results_file, "a") as f:
            f.write(json.dumps(rec) + "\n")
    if not keep:
        shutil.rmtree(work, ignore_errors=True)
    return rec
