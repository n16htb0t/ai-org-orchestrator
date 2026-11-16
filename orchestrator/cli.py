"""`orch` command line."""
from __future__ import annotations

import argparse
import json
import os
import sys
import tomllib
from pathlib import Path

PKG_ROOT = Path(__file__).resolve().parent.parent      # directory that contains the `orchestrator` package


def _orch(args):
    from .core.engine import Orchestrator
    return Orchestrator(Path(args.repo))


ACTING_AS: str | None = None          # set by the global --as option / $ORCH_AS


def human_id(o) -> str:
    """Identity of the human running this command (default: the Project Owner)."""
    if ACTING_AS:
        h = o.human_by(ACTING_AS)
        if not h:
            raise SystemExit(f"unknown human {ACTING_AS!r}: add them under [[humans]] in {o.layout.cfg('policy.toml')}")
        return f"human:{h['name']}"
    return f"human:{o.human['name']}"


# CLI command -> permission action (see Orchestrator.ROLE_ACTIONS); commands not listed are read-only or owner setup.
CMD_ACTION = {"pause": "pause", "resume": "resume", "stop": "stop", "retry": "retry", "unblock": "unblock",
              "cancel": "cancel", "note": "note", "directive": "directive", "answer": "answer", "memory": "memory",
              "override": "override", "staff": "org", "skill": "org", "release": "release", "changes": "changes",
              "run": "task", "plan": "task", "revert": "revert", "scout": "task", "task": "task", "build": "org", "proposal": "task"}


def cmd_init(args) -> int:
    from .core.engine import Orchestrator
    from .gitops.git import Git
    from .scaffold.scaffold import scaffold
    plan, dest = Path(args.plan).resolve(), Path(args.dest).resolve()
    if not plan.is_file():
        print(f"plan not found: {plan}"); return 2
    scaffold(dest, plan, args.name, layout=getattr(args, "layout", None) or "split")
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
    owners = PermissionManager(o.registry, o.layout).codeowners(f"@{login}")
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
    if getattr(args, "no_wait", False):
        o.ex["wait_for_human"] = False
    s = o.run(milestone=args.milestone, max_tasks=args.max_tasks)
    _print_status(s)
    return 0


def cmd_build(args) -> int:
    """One-shot: init (+GitHub) -> discovery -> plan -> run, milestone by milestone."""
    dest = Path(args.dest).resolve()
    from .core.layout import state_dir
    if not (state_dir(dest) / "state.db").exists():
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
    o = Orchestrator(dest)
    if o.policy.get("org", {}).get("design_after_discovery", False) and \
            not o.store.q("SELECT 1 FROM approvals WHERE kind='org' LIMIT 1"):
        res = staff(o)
        print(res["message"])
        if res["state"] == "pending":
            print("Org design waits for your approval; approve (or reject) it, then rerun `orch build`."); return 1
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
    from .core.layout import detect
    road = dest / detect(dest).spec("PROJECT_ROADMAP.md")
    text = road.read_text() if road.exists() else ""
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


def decide(o, aid: str, approved: bool, note: str = "", by: str | None = None) -> list[str]:
    """Decide a pending approval and carry out its effect (org design, release). Shared by the CLI and MCP server."""
    who = by or human_id(o)
    kind = (o.store.q("SELECT kind FROM approvals WHERE id=?", (aid,)) or [{"kind": ""}])[0]["kind"]
    if not o.can(who, kind if kind in o.OWNER_ONLY else ("approve" if approved else "changes")) and \
            not o.can(who, kind):
        raise SystemExit(f"{who.removeprefix('human:')} is not allowed to decide {kind} approvals")
    row = o.store.decide_approval(aid, approved, who, note or "")
    out = [f"{row['id']} {row['kind']} {row['subject']} -> {row['status']}"]
    if row["status"] != "approved":
        return out
    if row["kind"] == "org":
        o.org.apply()
        out.append(f"org design applied to {o.layout.cfg('departments.toml')} (main + integration)")
    elif row["kind"] == "release":
        sha = o.git.promote(o.git.integration, o.git.main)
        o.push(o.git.main)
        out.append(f"released integration -> {o.git.main} @ {sha[:10]}")
        rel = o.prs.release(sha)
        out.append(f"release: {rel}")
    return out


def cmd_approve(args) -> int:
    o = _orch(args)
    for line in decide(o, args.id, not args.reject, args.note or ""):
        print(line)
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


def cmd_eval(args) -> int:
    """Benchmark the AI organization on bundled reference projects with hidden tests (costs real tokens)."""
    from .evals.harness import run_suite, suites
    if args.list:
        print("\n".join(suites())); return 0
    results = Path(args.results).resolve()
    rc = 0
    for name in ([args.suite] if args.suite else suites()):
        rec = run_suite(name, max_usd=args.max_usd, keep=args.keep, results_file=results)
        print(f"{name}: hidden tests {rec['hidden_passed']}/{rec['hidden_total']} · ${rec['cost_usd']:.2f} · "
              f"{rec['calls']} calls · {rec['duration_sec']:.0f}s · attempts {rec['attempts']} · "
              f"rejections {rec['gate_rejections']}" + (f" · error {rec['error']}" if rec["error"] else ""))
        rc |= 0 if rec["pass_rate"] == 1.0 else 1
    print(f"results appended to {results}")
    return rc


def cmd_revert(args) -> int:
    o = _orch(args)
    sha = o.revert_task(args.id, human_id(o), args.reason or "")
    print(f"{args.id}: merge reverted on {o.git.integration} @ {sha[:10]}; task reopened with your reason as feedback")
    return 0


def cmd_forecast(args) -> int:
    o = _orch(args)
    f = o.forecast(args.milestone)
    print(f"{f['open_tasks']} open tasks{' in ' + args.milestone if args.milestone else ''}: ~${f['est_cost_usd']:.2f}, "
          f"~{f['est_hours']} h  (basis: {f['basis']}; budget left ${f['remaining_budget_usd']:.2f})")
    return 0


def cmd_events(args) -> int:
    o = _orch(args)
    rows = o.store.q("SELECT * FROM events WHERE (? IS NULL OR task_id=?) ORDER BY id DESC LIMIT ?", (args.task, args.task, args.n))
    for r in reversed(rows):
        print(f"{r['id']:>6} {r['task_id'] or '-':<12} {r['actor']:<22} {r['type']:<20} {r['data'][:160]}")
    return 0


# ---------------------------------------------------------------- human oversight (shared with the MCP server)
def staff(o) -> dict:
    """Ask the Org Designer for a project-specific org design. Auto-applied when policy [org] auto_apply is set."""
    aid = o.org.propose()
    if not aid:
        return {"state": "failed", "approval": None, "message": "org design proposal failed (see `orch events`)"}
    if o.policy.get("org", {}).get("auto_apply", False):
        o.store.decide_approval(aid, True, "human:auto-apply (policy)", "policy org.auto_apply = true")
        o.org.apply()
        o.notifier.send("org", "Org design applied", o.org.describe(json.loads(o.store.kv_get("org_proposal") or "{}")))
        return {"state": "applied", "approval": aid,
                "message": f"org design {aid} auto-applied (policy org.auto_apply); revert by editing {o.layout.cfg('departments.toml')}"}
    return {"state": "pending", "approval": aid,
            "message": f"org design proposed: review with `orch review`, then `orch approve {aid}` or `orch approve {aid} --reject`"}


def override(o, task_id: str, reason: str = "", by: str | None = None) -> str:
    """The human is the supreme authority: record an approved override, then put the task back to work."""
    by = by or human_id(o)
    t = o.store.get_task(task_id)
    if not t:
        raise KeyError(f"no such task: {task_id}")
    aid = o.store.request_approval("override", task_id, reason or f"override by {by}")
    o.store.decide_approval(aid, True, by, reason or "")
    if t.status == "failed":
        o.control.retry(task_id, by)
    else:
        o.control.unblock(task_id, by)
    return f"{task_id} overridden ({aid}) -> assigned"


def pending_questions(o) -> list[dict]:
    out = []
    for a in o.store.q("SELECT * FROM approvals WHERE kind='question' AND status='pending' ORDER BY ts"):
        try:
            d = json.loads(a["detail"] or "{}")
        except ValueError:
            d = {"question": a["detail"]}
        out.append({"id": a["id"], "task_id": a["subject"].split(":")[0], "question": d.get("question", ""),
                    "context": d.get("context", ""), "options": d.get("options", []), "blocking": d.get("blocking", False),
                    "agent": o.registry.display(d["agent"]) if d.get("agent") else ""})
    return out


def _commit_human_files(o, rels: list[str], message: str) -> None:
    """Commit human-owned files on the main checkout (only those paths) and mirror them onto integration."""
    files = {}
    for rel in rels:
        try:
            files[rel] = (o.repo / rel).read_text()
        except (OSError, UnicodeDecodeError):
            continue
    head = o.git.run("rev-parse", "--abbrev-ref", "HEAD", check=False)
    if head == o.git.main:
        o.git.run("add", "--", *rels, check=False)
        if o.git.run("diff", "--cached", "--name-only", "--", *rels, check=False):
            o.git.run("commit", "-q", "-m", message, "--", *rels, check=False)
    if files:
        o.git.commit_system_files(files, message)


def assign_skill(o, name: str, department: str) -> bool:
    """Add a skill to a department's `skills = [...]` in <cfg>/departments.toml. Returns False if already there."""
    from .orgdesign.designer import to_toml
    path = o.repo / o.layout.cfg("departments.toml")
    depts = tomllib.loads(path.read_text())["department"]
    d = next((x for x in depts if x["id"] == department), None)
    if d is None:
        raise KeyError(f"no such department: {department}")
    if name in d.get("skills", []):
        return False
    d["skills"] = [*d.get("skills", []), name]
    text = to_toml(depts)
    tomllib.loads(text)
    path.write_text(text)
    _commit_human_files(o, [o.layout.cfg("departments.toml")], f"chore(skills): assign skill {name} to {department}")
    o.store.event("skill_assigned", None, human_id(o), skill=name, department=department)
    return True


def cmd_pause(args) -> int:
    o = _orch(args)
    o.control.pause(human_id(o), args.reason or "")
    print("organization paused: running agents finish their current step; no new work starts. `orch resume` to continue.")
    return 0


def cmd_resume(args) -> int:
    o = _orch(args)
    o.control.resume(human_id(o))
    print("organization resumed")
    return 0


def cmd_stop(args) -> int:
    o = _orch(args)
    n = o.control.stop(args.task, human_id(o))
    print(f"{args.task} stop requested ({n} agent process(es) signalled)")
    return 0


def cmd_task_ctl(args) -> int:
    o = _orch(args)
    if not o.store.get_task(args.task):
        print(f"no such task: {args.task}"); return 2
    getattr(o.control, args.cmd)(args.task, human_id(o))
    print(f"{args.task} -> {o.store.get_task(args.task).status}")
    return 0


def cmd_note(args) -> int:
    o = _orch(args)
    if not o.store.get_task(args.task):
        print(f"no such task: {args.task}"); return 2
    nid = o.control.note(args.task, args.text, human_id(o), restart=args.restart)
    print(f"{nid} added to {args.task}" + (" (agent restarting with it)" if args.restart else ""))
    return 0


def cmd_directive(args) -> int:
    o = _orch(args)
    if args.action == "add":
        if not args.arg:
            print("directive text required"); return 2
        print(o.control.directive(args.arg, human_id(o)))
    elif args.action == "list":
        for d in o.store.directives():
            print(f"{d['id']}  {d['author']}: {d['text']}")
    else:
        if not args.arg:
            print("directive id required"); return 2
        o.store.deactivate_note(args.arg)
        o.store.event("directive_removed", None, human_id(o), id=args.arg)
        print(f"{args.arg} removed")
    return 0


def cmd_answer(args) -> int:
    o = _orch(args)
    row = o.control.answer(args.id, args.text, human_id(o))
    print(f"{row['id']} answered; task {row['subject'].split(':')[0]} gets the answer as a note")
    return 0


def cmd_questions(args) -> int:
    o = _orch(args)
    qs = pending_questions(o)
    if args.json:
        print(json.dumps(qs, indent=1)); return 0
    print(f"{len(qs)} pending question(s)")
    for q in qs:
        print(f"[{q['id']}] task {q['task_id']} — {q['agent']}{' (BLOCKING)' if q['blocking'] else ''}\n    {q['question']}")
        if q["context"]:
            print(f"    context: {q['context'][:300]}")
        if q["options"]:
            print("    options: " + " | ".join(q["options"]))
        print(f"    -> orch answer {q['id']} \"...\"\n")
    return 0


def cmd_memory(args) -> int:
    o = _orch(args)
    if args.action == "add":
        if not args.text:
            print("memory text required"); return 2
        if args.department:
            o.registry.dept(args.department)
        mid = o.store.add_memory(args.department, args.text, "human", "fact")
        print(mid or "already known; not added")
    else:
        for m in o.store.q("SELECT * FROM memory WHERE active=1 ORDER BY ts"):
            print(f"{m['id']} {m['department'] or 'all':<18} {m['kind']:<8} {m['source']:<10} {m['text'][:140]}")
    return 0


def cmd_skill(args) -> int:
    o = _orch(args)
    if args.action == "list":
        depts = tomllib.loads((o.repo / o.layout.cfg("departments.toml")).read_text())["department"]
        glob = set(o.policy.get("skills", {}).get("global", []))
        for name, sk in o.skills.all().items():
            where = [d["id"] for d in depts if name in d.get("skills", [])] + (["(global)"] if name in glob else [])
            print(f"{name:<28} {', '.join(where) or '-':<30} {sk.description[:80]}")
        return 0
    if args.action == "add":
        if not args.arg:
            print("skill path required"); return 2
        sk = o.skills.add(args.arg)
        top = Path(sk.path)
        root = o.repo / (top.parent if top.name == "SKILL.md" else top)
        rels = ([str(p.relative_to(o.repo)) for p in sorted(root.rglob("*")) if p.is_file()] if root.is_dir()
                else [sk.path])
        _commit_human_files(o, rels, f"chore(skills): add skill {sk.name}")
        print(f"skill {sk.name} installed at {sk.path}")
        for d in args.department or []:
            assign_skill(o, sk.name, d)
            print(f"  assigned to {d}")
        return 0
    if not args.arg or not args.department:
        print("usage: orch skill assign NAME --department D"); return 2
    if args.arg not in o.skills.all():
        print(f"unknown skill {args.arg}; install it with `orch skill add PATH`"); return 2
    for d in args.department:
        print(f"{args.arg} -> {d}" + ("" if assign_skill(o, args.arg, d) else " (already assigned)"))
    return 0


def cmd_staff(args) -> int:
    o = _orch(args)
    res = staff(o)
    print(res["message"])
    return 0 if res["state"] != "failed" else 1


def cmd_override(args) -> int:
    o = _orch(args)
    print(override(o, args.task, args.reason or ""))
    return 0


def cmd_mcp(args) -> int:
    from .mcp.server import serve
    return serve(Path(args.repo))


def mcp_config(repo: Path) -> dict:
    return {"command": "python3", "args": ["-m", "orchestrator", "-C", str(repo), "mcp"],
            "env": {"PYTHONPATH": str(PKG_ROOT)}}


def cmd_claude_setup(args) -> int:
    import shlex
    repo = Path(args.repo).resolve()
    cfg = mcp_config(repo)
    if args.global_:
        cmd = ["claude", "mcp", "add", "orch", "--scope", "user", "-e", f"PYTHONPATH={cfg['env']['PYTHONPATH']}",
               "--", cfg["command"], *cfg["args"]]
        print("Run this to register the orch MCP server for all your Claude Code sessions:\n")
        print("  " + " ".join(shlex.quote(c) for c in cmd))
        return 0
    from .gitops.git import Git
    git = Git(repo)
    is_git = (repo / ".git").exists()
    clean = is_git and not git.run("status", "--porcelain", check=False)
    mcp_path = repo / ".mcp.json"
    data = {}
    if mcp_path.exists():
        try:
            data = json.loads(mcp_path.read_text() or "{}")
        except ValueError:
            print(f"{mcp_path} is not valid JSON; fix or remove it first"); return 2
    data.setdefault("mcpServers", {})["orch"] = cfg
    mcp_path.write_text(json.dumps(data, indent=2) + "\n")
    tpl = Path(__file__).parent / "scaffold" / "templates" / "claude" / "orch.md"
    cmd_path = repo / ".claude" / "commands" / "orch.md"
    cmd_path.parent.mkdir(parents=True, exist_ok=True)
    cmd_path.write_text(tpl.read_text().replace("{repo}", str(repo)))
    rels = [".mcp.json", ".claude/commands/orch.md"]
    print(f"wrote {mcp_path}\nwrote {cmd_path}")
    if clean and git.run("rev-parse", "--abbrev-ref", "HEAD", check=False) == git.main:
        git.run("add", "--", *rels)
        if git.run("diff", "--cached", "--name-only", check=False):
            git.run("commit", "-q", "-m", "chore(claude): add Claude Code MCP server config and /orch command", "--", *rels)
            print(f"committed on {git.main} (human-owned paths: .mcp.json, .claude/)")
    elif is_git:
        print("repo not clean (or not on main); files written but not committed")
    print(f"\nOpen Claude Code in the org repo (cd {repo} && claude), approve the project MCP server `orch`, "
          "then type /orch.")
    return 0


def cmd_migrate_layout(args) -> int:
    from .core.migrate import migrate_layout
    return migrate_layout(Path(args.repo).resolve(), dry_run=args.dry_run, force=args.force)


def cmd_dashboard(args) -> int:
    from .dashboard.server import serve
    serve(_orch(args), port=args.port)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="orch", description="AI SDLC orchestration engine")
    ap.add_argument("-C", "--repo", default=None, help="organization repo (default: $ORCH_REPO or cwd)")
    ap.add_argument("--as", dest="acting_as", default=None,
                    help="act as this human (name or GitHub handle from [[humans]]); default: the Project Owner")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def init_args(p):
        p.add_argument("plan"); p.add_argument("--dest", required=True); p.add_argument("--name", required=True)
        p.add_argument("--github", action="store_true"); p.add_argument("--public", action="store_true")
        p.add_argument("--repo-name")
        p.add_argument("--layout", choices=["split", "legacy"], default="split",
                       help="split (default): product in app/, orchestration history in .ai-org/; legacy: old flat layout")

    p = sub.add_parser("init", help="scaffold the organization repo from PLAN.md"); init_args(p); p.set_defaults(f=cmd_init)
    p = sub.add_parser("build", help="init + discovery + plan + run, milestone by milestone"); init_args(p)
    p.add_argument("--yes", action="store_true", help="human pre-authorization of the discovery/vision gate")
    p.add_argument("--milestones"); p.add_argument("--max-tasks", type=int)
    p.add_argument("--continue-on-block", action="store_true"); p.set_defaults(f=cmd_build)
    p = sub.add_parser("github", help="create/connect the GitHub repo, push, protect branches")
    p.add_argument("--name", required=True); p.add_argument("--public", action="store_true"); p.set_defaults(f=cmd_github)
    p = sub.add_parser("discover"); p.add_argument("--yes", action="store_true"); p.set_defaults(f=cmd_discover)
    p = sub.add_parser("plan"); p.add_argument("--milestones", required=True); p.set_defaults(f=cmd_plan)
    p = sub.add_parser("run"); p.add_argument("--milestone"); p.add_argument("--max-tasks", type=int)
    p.add_argument("--no-wait", action="store_true", help="exit instead of waiting while items wait on a human")
    p.set_defaults(f=cmd_run)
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
    p = sub.add_parser("revert", help="undo a merged task (revert on integration) and reopen it")
    p.add_argument("id"); p.add_argument("--reason"); p.set_defaults(f=cmd_revert)
    p = sub.add_parser("forecast", help="estimate cost and time of the remaining work from this project's history")
    p.add_argument("--milestone"); p.set_defaults(f=cmd_forecast)
    p = sub.add_parser("eval", help="benchmark the organization on reference projects with hidden tests")
    p.add_argument("--suite"); p.add_argument("--list", action="store_true"); p.add_argument("--keep", action="store_true")
    p.add_argument("--max-usd", type=float, default=10.0)
    p.add_argument("--results", default=str(PKG_ROOT / "evals" / "results.jsonl")); p.set_defaults(f=cmd_eval)
    p = sub.add_parser("events"); p.add_argument("--task"); p.add_argument("-n", type=int, default=60); p.set_defaults(f=cmd_events)
    p = sub.add_parser("dashboard"); p.add_argument("--port", type=int, default=8765); p.set_defaults(f=cmd_dashboard)
    p = sub.add_parser("pause", help="pause the organization (no new agent work starts)")
    p.add_argument("--reason"); p.set_defaults(f=cmd_pause)
    p = sub.add_parser("resume", help="resume after a pause"); p.set_defaults(f=cmd_resume)
    p = sub.add_parser("stop", help="stop a task now (kills its running agent; it parks as blocked)")
    p.add_argument("task"); p.set_defaults(f=cmd_stop)
    for name, hlp in (("retry", "retry a task from scratch (attempts reset)"), ("unblock", "put a blocked task back to work"),
                      ("cancel", "cancel a task")):
        p = sub.add_parser(name, help=hlp); p.add_argument("task"); p.set_defaults(f=cmd_task_ctl)
    p = sub.add_parser("note", help="add instructions to a task (injected into every later prompt)")
    p.add_argument("task"); p.add_argument("text")
    p.add_argument("--restart", action="store_true", help="restart the running agent with the note now")
    p.set_defaults(f=cmd_note)
    p = sub.add_parser("directive", help="org-wide standing instructions: add TEXT | list | remove ID")
    p.add_argument("action", choices=["add", "list", "remove"]); p.add_argument("arg", nargs="?"); p.set_defaults(f=cmd_directive)
    p = sub.add_parser("answer", help="answer an agent's question"); p.add_argument("id"); p.add_argument("text")
    p.set_defaults(f=cmd_answer)
    p = sub.add_parser("questions", help="pending questions from agents, with options")
    p.add_argument("--json", action="store_true"); p.set_defaults(f=cmd_questions)
    p = sub.add_parser("memory", help="team memory: add TEXT [--department D] | list")
    p.add_argument("action", choices=["add", "list"]); p.add_argument("text", nargs="?"); p.add_argument("--department")
    p.set_defaults(f=cmd_memory)
    p = sub.add_parser("skill", help="skills: add PATH [--department D ...] | list | assign NAME --department D")
    p.add_argument("action", choices=["add", "list", "assign"]); p.add_argument("arg", nargs="?")
    p.add_argument("--department", action="append"); p.set_defaults(f=cmd_skill)
    p = sub.add_parser("staff", help="propose a project-specific org design (Org Designer agent)"); p.set_defaults(f=cmd_staff)
    p = sub.add_parser("override", help="human override: put a blocked/failed task back to work, on your authority")
    p.add_argument("task"); p.add_argument("--reason"); p.set_defaults(f=cmd_override)
    p = sub.add_parser("mcp", help="run the MCP server (stdio) for Claude Code"); p.set_defaults(f=cmd_mcp)
    p = sub.add_parser("migrate-layout", help="move a legacy repo to app/ + .ai-org/ and its state to ~/.orch/projects/")
    p.add_argument("--dry-run", action="store_true"); p.add_argument("--force", action="store_true",
                   help="migrate even while tasks are in progress or in review")
    p.set_defaults(f=cmd_migrate_layout)
    p = sub.add_parser("claude-setup", help="connect this org repo to Claude Code (.mcp.json + /orch command)")
    p.add_argument("--global", dest="global_", action="store_true",
                   help="print the `claude mcp add` command for a user-wide server instead of writing files")
    p.set_defaults(f=cmd_claude_setup)
    args = ap.parse_args(argv)
    if args.repo is None:
        args.repo = os.environ.get("ORCH_REPO") or "."
    global ACTING_AS
    ACTING_AS = args.acting_as or os.environ.get("ORCH_AS")
    action = CMD_ACTION.get(args.cmd)
    if action and ACTING_AS and args.cmd not in ("init", "build"):
        o = _orch(args)
        if not o.can(ACTING_AS, action):
            h = o.human_by(ACTING_AS)
            print(f"{ACTING_AS} is not allowed to `{args.cmd}`" + (f" (roles: {', '.join(h['roles'])})" if h else
                                                                    " (unknown human)"))
            return 3
    if getattr(args, "dest", None) and args.cmd in ("init", "build"):
        args.repo = args.dest
    return args.f(args)


if __name__ == "__main__":
    sys.exit(main())
