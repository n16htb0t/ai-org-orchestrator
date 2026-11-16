"""`orch` command line."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _orch(args):
    from .core.engine import Orchestrator
    return Orchestrator(Path(args.repo))


def cmd_init(args) -> int:
    from .core.engine import Orchestrator
    from .gitops.git import Git
    from .scaffold.scaffold import scaffold
    plan, dest = Path(args.plan).resolve(), Path(args.dest).resolve()
    if not plan.is_file():
        print(f"plan not found: {plan}"); return 2
    scaffold(dest, plan, args.name)
    Git(dest).init()
    o = Orchestrator(dest)
    o.store.kv_set("project_name", args.name)
    o.store.event("initialized", None, "human", plan=str(plan), name=args.name)
    print(f"organization repo ready: {dest}")
    if args.github:
        return cmd_github(argparse.Namespace(repo=str(dest), name=args.repo_name or f"{_slug(args.name)}-ai-organization",
                                             public=args.public))
    return 0


def _slug(s: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def cmd_github(args) -> int:
    from .gitops.github import GitHub
    from .permissions.permissions import PermissionManager
    o = _orch(args)
    gh = GitHub(o.repo)
    ok, msg = gh.available()
    if not ok:
        print(f"GitHub unavailable: {msg}\nConfigure `gh auth login`, then rerun `orch github`."); return 1
    login = gh.login()
    owners = PermissionManager(o.registry).codeowners(f"@{login}")
    co = o.repo / ".github" / "CODEOWNERS"
    if co.read_text() != owners:
        same = o.git.sha(o.git.main) == o.git.sha(o.git.integration)
        co.write_text(owners)
        o.git.run("add", ".github/CODEOWNERS")
        o.git.run("commit", "-q", "-m", "chore: set CODEOWNERS owner")
        if same:
            o.git.run("branch", "-f", o.git.integration, o.git.main)
        else:
            o.git.commit_system_files({".github/CODEOWNERS": owners}, "chore: set CODEOWNERS owner")
    r = gh.create_repo(args.name, private=not args.public, description=f"{o.project_name} — AI organization")
    print(json.dumps(r))
    if not r.get("ok"):
        return 1
    p = gh.push(o.git.main, o.git.integration)
    print("push:", p)
    owner_repo = r["url"].rstrip("/").split("github.com/")[-1]
    for b in (o.git.main, o.git.integration):
        res = gh.protect(owner_repo, b, ["ownership"])
        o.store.event("branch_protection", None, "human", branch=b, **res)
        print(f"protect {b}:", res if res["ok"] else f"NOT APPLIED — {res['error'][:200]}")
    o.store.kv_set("github_url", r["url"])
    o.store.event("github_repo", None, "human", **r)
    return 0


def cmd_discover(args) -> int:
    o = _orch(args)
    if args.yes:
        o.set_preauth(o.preauth | {"discovery"})
    t = o.discover()
    print(f"discovery task {t.id}")
    o.run(milestone="M0")
    t = o.store.get_task(t.id)
    print(f"discovery -> {t.status}")
    return 0 if t.status == "completed" else 1


def cmd_plan(args) -> int:
    o = _orch(args)
    created = o.plan([m.strip() for m in args.milestones.split(",") if m.strip()])
    for t in created:
        print(f"{t.id}  {t.milestone:<4} {t.department:<18} c{t.complexity} {t.risk:<8} {t.title}")
    print(f"{len(created)} tasks planned")
    return 0


def cmd_run(args) -> int:
    o = _orch(args)
    s = o.run(milestone=args.milestone, max_tasks=args.max_tasks)
    _print_status(s)
    return 0


def cmd_build(args) -> int:
    """One-shot: init (+GitHub) -> discovery -> plan -> run, milestone by milestone."""
    dest = Path(args.dest).resolve()
    if not (dest / ".orch" / "state.db").exists():
        rc = cmd_init(args)
        if rc:
            return rc
    ns = argparse.Namespace(repo=str(dest), yes=args.yes)
    from .core.engine import Orchestrator
    o = Orchestrator(dest)
    if args.yes:
        o.set_preauth(o.preauth | {"discovery"})
    if not o.store.approved("vision", "PROJECT_VISION.md"):
        if cmd_discover(ns) != 0:
            print("discovery not completed; see `orch status` (vision needs approval unless --yes)"); return 1
    milestones = [m.strip() for m in (args.milestones or "").split(",") if m.strip()]
    if not milestones:
        milestones = _roadmap_milestones(dest)
    prev = None
    for m in milestones:
        o = Orchestrator(dest)
        if prev:
            state = o.milestone_review(prev)
            if state != "approved":
                aid = o.store.q("SELECT id FROM approvals WHERE kind='milestone' AND subject=? AND status='pending'", (prev,))
                print(f"Milestone {prev} is waiting for {o.human['name']} ({o.human['title']}). "
                      f"Review it, then: orch approve {aid[0]['id'] if aid else '<id>'}   or   "
                      f"orch changes {aid[0]['id'] if aid else '<id>'} --note '...'")
                return 1
            if o.policy.get("scout", {}).get("after_milestone_signoff", True) and "competitive-intelligence" in o.registry.departments:
                o.scout(label=f"after {prev}")
        prev = m
        print(f"=== milestone {m} ===")
        o.plan([m])
        s = o.run(milestone=m, max_tasks=args.max_tasks)
        _print_status(s)
        open_ = [t for t in o.store.tasks(milestone=m) if t.status not in ("completed", "cancelled")]
        if open_ and not args.continue_on_block:
            print(f"milestone {m} not complete ({len(open_)} open). Resolve blockers/approvals, then rerun."); return 1
    return 0


def _roadmap_milestones(dest: Path) -> list[str]:
    import re
    text = (dest / "PROJECT_ROADMAP.md").read_text() if (dest / "PROJECT_ROADMAP.md").exists() else ""
    seen = []
    for m in re.findall(r"\bM\d+[a-z]?\b", text):
        if m not in seen and m != "M0":
            seen.append(m)
    return seen


def _print_status(s: dict) -> None:
    p = s["project"]
    print(f"\n{p['name']}: {p['progress_pct']}% | stage {p['current_stage']} | milestone {p['active_milestone']} | "
          f"health {p['health']} | spend ${s['cost']['total_usd']:.2f}")
    print("tasks:", json.dumps(p["status"]))
    for b in p["blockers"][:15]:
        print(f"  BLOCKER {b['id']} [{b['department']}] {b['status']}: {b['title']}")
    for a in s["vision_board"]["pending_approvals"]:
        print(f"  APPROVAL {a['id']} {a['kind']} {a['subject']}: {a['detail']}")
    q = s["qa"]
    print(f"qa: gate runs {q['gate_runs']} pass {q['passed']} fail {q['failed']} | open defects {q['open_defects']} {q['defects_by_severity']}")


def cmd_status(args) -> int:
    o = _orch(args)
    s = o.summary()
    if args.json:
        print(json.dumps(s, indent=1, default=list)); return 0
    _print_status(s)
    if args.tasks:
        for t in o.store.tasks():
            print(f"{t.id} {t.status:<11} {t.milestone or '-':<4} {t.department:<18} {o.registry.display(t.agent)[:34]:<34} a{t.attempts} {t.title[:60]}")
    return 0


def cmd_review(args) -> int:
    """The human reviewer's inbox: everything waiting on you, with context."""
    o = _orch(args)
    rows = o.store.q("SELECT * FROM approvals WHERE status='pending' ORDER BY ts")
    print(f"{o.human['name']} — {o.human['title']}: {len(rows)} item(s) waiting\n")
    for a in rows:
        print(f"[{a['id']}] {a['kind'].upper()} {a['subject']}\n    {a['detail']}")
        if a["kind"] == "gate":
            t = o.store.get_task(a["subject"].split("#")[0])
            if t:
                print(f"    owner: {o.registry.display(t.agent)} ({t.department}) · branch {t.branch}")
                for g in o.store.gate_records(t.id, t.attempts):
                    print(f"    gate {g['gate']:<10} {g['decision']:<22} {o.registry.display(g['reviewer'])}")
        print(f"    -> orch approve {a['id']}   |   orch changes {a['id']} --note '...'\n")
    return 0


def cmd_changes(args) -> int:
    args.reject = True
    if not args.note:
        print("--note is required: tell the team what to change"); return 2
    return cmd_approve(args)


def cmd_approve(args) -> int:
    o = _orch(args)
    row = o.store.decide_approval(args.id, not args.reject, f"human:{o.human['name']}", args.note or "")
    print(f"{row['id']} {row['kind']} {row['subject']} -> {row['status']}")
    if row["kind"] == "release" and row["status"] == "approved":
        sha = o.git.promote(o.git.integration, o.git.main)
        o.push(o.git.main)
        print(f"released integration -> {o.git.main} @ {sha[:10]}")
    return 0


def cmd_release(args) -> int:
    o = _orch(args)
    s = o.summary()
    q = s["qa"]
    problems = []
    if q["defects_by_severity"].get("P0") or q["defects_by_severity"].get("P1"):
        problems.append("unresolved P0/P1 defects")
    open_ = [t for t in o.store.tasks() if t.kind in ("work", "discovery") and t.status not in ("completed", "cancelled")
             and (not args.milestone or t.milestone == args.milestone)]
    if open_:
        problems.append(f"{len(open_)} unfinished tasks")
    if problems:
        print("release gate FAILED:", "; ".join(problems)); return 1
    sha = o.git.sha(o.git.integration)
    aid = o.store.request_approval("release", sha, f"promote integration@{sha[:10]} to {o.git.main}")
    print(f"release candidate {sha[:10]} passed automated gates. Human approval required: orch approve {aid}")
    return 0


def cmd_task(args) -> int:
    o = _orch(args)
    if args.action == "add":
        t = o.create_task(actor="human", title=args.title, department=args.department, description=args.description or "",
                          milestone=args.milestone, risk=args.risk, acceptance=args.acceptance or [])
        print(t.id if t else "duplicate; not created")
    elif args.action == "show":
        t = o.store.get_task(args.id)
        print(json.dumps(t.__dict__, indent=1, default=str))
        for g in o.store.gate_records(t.id):
            print(f"gate a{g['attempt']} {g['gate']:<10} {g['decision']:<22} {g['reviewer']}")
    elif args.action in ("retry", "unblock"):
        t = o.store.get_task(args.id)
        if args.action == "retry":
            t.attempts = 0
        o.store.save_task(t)
        o.store.set_status(t, "assigned", actor="human", reason=args.action)
        print(f"{t.id} -> assigned")
    elif args.action == "cancel":
        t = o.store.get_task(args.id)
        o.store.set_status(t, "cancelled", actor="human")
        print(f"{t.id} -> cancelled")
    return 0


def cmd_scout(args) -> int:
    o = _orch(args)
    t = o.scout(args.label)
    if not t:
        print("a scan with this label already exists"); return 1
    print(f"scout task {t.id} ({o.registry.display(t.agent)})")
    if args.now:
        o.run(milestone=None, max_tasks=None) if args.all else o.run_task(t.id)
        t = o.store.get_task(t.id)
        print(f"{t.id} -> {t.status}")
        for p in o.store.q("SELECT id, title FROM proposals WHERE task_id=?", (t.id,)):
            print(f"  {p['id']} {p['title']}")
    return 0


def cmd_proposal(args) -> int:
    o = _orch(args)
    if args.action == "list":
        for p in o.store.q("SELECT * FROM proposals WHERE (? IS NULL OR status=?) ORDER BY ts", (args.status, args.status)):
            print(f"{p['id']} {p['status']:<9} {p['department']:<16} {p['title'][:90]}")
        return 0
    p = o.decide_proposal(args.id, args.action == "accept", "human:cli", args.note or "", args.department)
    print(f"{p['id']} -> {p['status']}" + (f" (task {p['task_created']})" if p.get("task_created") else ""))
    return 0


def cmd_events(args) -> int:
    o = _orch(args)
    rows = o.store.q("SELECT * FROM events WHERE (? IS NULL OR task_id=?) ORDER BY id DESC LIMIT ?", (args.task, args.task, args.n))
    for r in reversed(rows):
        print(f"{r['id']:>6} {r['task_id'] or '-':<12} {r['actor']:<22} {r['type']:<20} {r['data'][:160]}")
    return 0


def cmd_dashboard(args) -> int:
    from .dashboard.server import serve
    serve(_orch(args), port=args.port)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="orch", description="AI SDLC orchestration engine")
    ap.add_argument("-C", "--repo", default=".", help="organization repo (default: cwd)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def init_args(p):
        p.add_argument("plan"); p.add_argument("--dest", required=True); p.add_argument("--name", required=True)
        p.add_argument("--github", action="store_true"); p.add_argument("--public", action="store_true")
        p.add_argument("--repo-name")

    p = sub.add_parser("init", help="scaffold the organization repo from PLAN.md"); init_args(p); p.set_defaults(f=cmd_init)
    p = sub.add_parser("build", help="init + discovery + plan + run, milestone by milestone"); init_args(p)
    p.add_argument("--yes", action="store_true", help="human pre-authorization of the discovery/vision gate")
    p.add_argument("--milestones"); p.add_argument("--max-tasks", type=int)
    p.add_argument("--continue-on-block", action="store_true"); p.set_defaults(f=cmd_build)
    p = sub.add_parser("github", help="create/connect the GitHub repo, push, protect branches")
    p.add_argument("--name", required=True); p.add_argument("--public", action="store_true"); p.set_defaults(f=cmd_github)
    p = sub.add_parser("discover"); p.add_argument("--yes", action="store_true"); p.set_defaults(f=cmd_discover)
    p = sub.add_parser("plan"); p.add_argument("--milestones", required=True); p.set_defaults(f=cmd_plan)
    p = sub.add_parser("run"); p.add_argument("--milestone"); p.add_argument("--max-tasks", type=int); p.set_defaults(f=cmd_run)
    p = sub.add_parser("status"); p.add_argument("--json", action="store_true"); p.add_argument("--tasks", action="store_true"); p.set_defaults(f=cmd_status)
    p = sub.add_parser("review", help="your inbox as Main Reviewer: everything waiting on you"); p.set_defaults(f=cmd_review)
    p = sub.add_parser("changes", help="request changes on a pending item; the note goes back to the team as feedback")
    p.add_argument("id"); p.add_argument("--note", required=True); p.set_defaults(f=cmd_changes)
    p = sub.add_parser("approve"); p.add_argument("id"); p.add_argument("--reject", action="store_true"); p.add_argument("--note"); p.set_defaults(f=cmd_approve)
    p = sub.add_parser("release"); p.add_argument("--milestone"); p.set_defaults(f=cmd_release)
    p = sub.add_parser("task"); p.add_argument("action", choices=["add", "show", "retry", "unblock", "cancel"])
    p.add_argument("id", nargs="?"); p.add_argument("--title"); p.add_argument("--department"); p.add_argument("--description")
    p.add_argument("--milestone"); p.add_argument("--risk", default="medium"); p.add_argument("--acceptance", action="append")
    p.set_defaults(f=cmd_task)
    p = sub.add_parser("scout", help="competitive-intelligence / open-source scan -> Vision Board proposals")
    p.add_argument("--label"); p.add_argument("--now", action="store_true", help="run the scan immediately")
    p.add_argument("--all", action="store_true", help="with --now: also run other ready tasks"); p.set_defaults(f=cmd_scout)
    p = sub.add_parser("proposal", help="Vision Board proposals: list / accept / reject")
    p.add_argument("action", choices=["list", "accept", "reject"]); p.add_argument("id", nargs="?")
    p.add_argument("--status"); p.add_argument("--department"); p.add_argument("--note"); p.set_defaults(f=cmd_proposal)
    p = sub.add_parser("events"); p.add_argument("--task"); p.add_argument("-n", type=int, default=60); p.set_defaults(f=cmd_events)
    p = sub.add_parser("dashboard"); p.add_argument("--port", type=int, default=8765); p.set_defaults(f=cmd_dashboard)
    args = ap.parse_args(argv)
    if getattr(args, "dest", None) and args.cmd in ("init", "build"):
        args.repo = args.dest
    return args.f(args)


if __name__ == "__main__":
    sys.exit(main())
