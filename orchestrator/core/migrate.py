"""`orch migrate-layout`: move a legacy repo (everything at the root, config in orchestration/, state in .orch/)
to the split layout (product in app/, orchestration history in .ai-org/, state in ~/.orch/projects/<id>/).

Path mapping (legacy -> split):
    PROJECT_*.md (root)            -> .ai-org/spec/PROJECT_*.md
    orchestration/                 -> .ai-org/config/
    departments/ tasks/ vision-board/ quality/ reviews/ shared/ integration/ monitoring/ -> .ai-org/<same>/
    <source_root>/ (project-source) -> app/
    infrastructure/                -> app/infrastructure/
    docs/                          -> app/docs/
    <repo>/.orch/                  -> $ORCH_HOME/projects/<slug>-<hash>/   (worktrees removed first)

The same mapping commit is made on main, on integration and on every open task branch `dept/*/*`. Task branches are
first synced with the pre-migration integration (as the engine does at the start of every attempt), then mapped,
then the integration migration commit is recorded as merged (`-s ours`, the trees already agree), so later merges
see one shared migration instead of two independent rename sets."""
from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from .layout import HISTORY_DIRS, LEGACY_CFG, SPLIT_CFG, Layout, home_state_dir

COMMIT_MSG = "chore: migrate to app/ + .ai-org/ layout"
NEW = Layout("app", ".ai-org")
IDENT = ["-c", "user.name=AI Orchestrator", "-c", "user.email=orchestrator@localhost"]


def git(cwd: Path, *args: str, check: bool = True) -> str:
    p = subprocess.run(["git", *IDENT, *args], cwd=cwd, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout.strip()


# ------------------------------------------------------------------------- mapping
def top_moves(names: list[str], src: str) -> list[tuple[str, str]]:
    """(old, new) top-level moves for the entries present at a tree root. Product first (app/ must exist before
    infrastructure/ and docs/ move into it)."""
    present = set(names)
    out = []
    if src in present and src != NEW.src:
        out.append((src, NEW.src))
    for name, dest in (("infrastructure", NEW.source("infrastructure")), ("docs", NEW.source("docs"))):
        if name in present:
            out.append((name, dest))
    if "orchestration" in present:
        out.append(("orchestration", NEW.cfg().rstrip("/")))
    out += [(n, NEW.spec(n)) for n in sorted(present) if re.fullmatch(r"PROJECT_[^/]*\.md", n)]
    out += [(d, NEW.org(d)) for d in HISTORY_DIRS if d in present]
    return out


def map_path(path: str, src: str) -> str:
    """Where a legacy repo path lives in the split layout."""
    head, _, rest = path.partition("/")
    for old, new in top_moves([head], src):
        if old == head:
            return f"{new}/{rest}" if rest or path.endswith("/") else new
    return path


def tokenize_glob(g: str, src: str = "project-source") -> str:
    """Legacy literal glob -> layout-token glob ({src} {org} {spec} {cfg}). Token globs are left alone."""
    if g.startswith(("{org}", "{spec}", "{cfg}", "{src}")):
        return g
    if g.startswith(src + "/"):
        return "{src}/" + g[len(src) + 1:]
    if g.startswith("PROJECT_"):
        return "{spec}" + g
    if g.startswith("orchestration/"):
        return "{cfg}" + g[len("orchestration/"):]
    for name in ("infrastructure", "docs"):
        if g == name or g.startswith(name + "/"):
            return "{src}/" + g
    head = g.split("/", 1)[0]
    if head in HISTORY_DIRS:
        return "{org}" + g
    return g


def tokenize_departments(text: str, src: str = "project-source") -> str:
    """Rewrite the string items of every write/exclude array (single- or multi-line), keeping comments."""
    out, inside = [], False
    for line in text.splitlines(keepends=True):
        starts = re.match(r"\s*(write|exclude)\s*=\s*\[", line)
        if starts or inside:
            inside = "]" not in line.split("#", 1)[0]
            line = re.sub(r'"([^"]*)"', lambda m: '"' + tokenize_glob(m.group(1), src) + '"', line)
        out.append(line)
    return "".join(out)


def rewrite_policy(text: str, src: str) -> str:
    text = re.sub(r'(?m)^source_root\s*=\s*"[^"]*"[^\n]*$',
                  f'source_root = "{NEW.src}"\norg_root = "{NEW.org_root}"', text, count=1)
    if not re.search(r"(?m)^org_root\s*=", text):
        text = text.replace("[project]\n", f'[project]\norg_root = "{NEW.org_root}"\n', 1)
    text = text.replace(r"^PROJECT_VISION\\.md$", r"^(\\.ai-org/spec/)?PROJECT_VISION\\.md$")
    text = re.sub(rf"(?<![\w/-]){re.escape(src)}/", "{src}/", text)
    return text.replace("orchestration/skills/", ".ai-org/config/skills/")


def rewrite_readme(text: str, src: str) -> str:
    """Point the root README's backticked paths at the new layout."""
    def fix(m):
        p = m.group(1)
        if "/" not in p and not p.startswith("PROJECT_"):     # `integration`, `main`: branch names, not paths
            return m.group(0)
        if p.startswith(("PROJECT_", src + "/", "orchestration/", "infrastructure/", "docs/")) or \
                p.split("/", 1)[0] in HISTORY_DIRS:
            return f"`{map_path(p, src)}`"
        return m.group(0)
    return re.sub(r"`([^`\s]+)`", fix, text)


def _move(wt: Path, old: str, new: str) -> None:
    """git mv the tracked content, then carry untracked/ignored leftovers (node_modules, .venv...) along."""
    o, n = wt / old, wt / new
    if not o.exists():
        return
    n.parent.mkdir(parents=True, exist_ok=True)
    tracked = git(wt, "ls-files", "--", old, check=False)
    if tracked and not n.exists():
        git(wt, "mv", "-k", old, new)
    elif tracked:
        for rel in tracked.splitlines():
            dest = n / Path(rel).relative_to(old)
            dest.parent.mkdir(parents=True, exist_ok=True)
            git(wt, "mv", "-k", rel, str(dest.relative_to(wt)))
    if o.is_dir():
        for item in sorted(o.rglob("*"), reverse=True):        # leftovers: untracked / ignored files
            if item.is_file() or item.is_symlink():
                dest = n / item.relative_to(o)
                if not dest.exists():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(item), str(dest))
        for d in sorted((p for p in o.rglob("*") if p.is_dir()), reverse=True):
            if not any(d.iterdir()):
                d.rmdir()
        if o.exists() and not any(o.iterdir()):
            o.rmdir()
    elif o.exists() and not n.exists():
        shutil.move(str(o), str(n))


def apply_mapping(wt: Path, src: str, owner: str | None = None) -> bool:
    """Run the full migration on a checkout of one branch and commit it. Returns True when a commit was made."""
    from ..registry.registry import Registry
    from ..scaffold.scaffold import write_github, write_readmes
    names = [p.name for p in wt.iterdir() if p.name != ".git"]
    for old, new in top_moves(names, src):
        _move(wt, old, new)
    pol, dep = wt / NEW.cfg("policy.toml"), wt / NEW.cfg("departments.toml")
    if pol.exists():
        pol.write_text(rewrite_policy(pol.read_text(), src))
    if dep.exists():
        dep.write_text(tokenize_departments(dep.read_text(), src))
    readme = wt / "README.md"
    if readme.exists():
        readme.write_text(rewrite_readme(readme.read_text(), src))
    reg = Registry.load(dep if dep.exists() else None, layout=NEW)
    co = wt / ".github" / "CODEOWNERS"
    if owner is None:
        m = re.search(r"(?m)^\*\s+(\S+)", co.read_text()) if co.exists() else None
        owner = m.group(1) if m else "@OWNER"
    generated = write_github(wt, reg, NEW, owner) + write_readmes(wt, NEW, reg)
    # only what the migration touched: renames are staged by git mv, rewrites by -u; untracked files stay untracked
    git(wt, "add", "-u", "--", ".")
    git(wt, "add", "--", *generated)
    if not git(wt, "diff", "--cached", "--name-only", check=False):
        return False
    git(wt, "commit", "-q", "--no-verify", "-m", COMMIT_MSG)
    return True


# ------------------------------------------------------------------------- the command
def _open_branches(repo: Path, db: Path | None) -> list[str]:
    refs = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/dept/").split()
    status = {}
    if db and db.exists():
        con = sqlite3.connect(db)
        status = dict(con.execute("SELECT id, status FROM tasks").fetchall())
        con.close()
    return [b for b in refs if status.get(b.rsplit("/", 1)[-1]) not in ("completed", "cancelled")]


def _busy(db: Path | None) -> list[tuple[str, str, str]]:
    if not db or not db.exists():
        return []
    con = sqlite3.connect(db)
    rows = con.execute("SELECT id, status, title FROM tasks WHERE status IN ('in_progress','review')").fetchall()
    con.close()
    return rows


def _running_pid(state: Path) -> int | None:
    try:
        pid = int((state / "run.pid").read_text().strip())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def migrate_layout(repo: Path, dry_run: bool = False, force: bool = False, log=print) -> int:
    repo = Path(repo).resolve()
    import tomllib
    legacy_state, new_state = repo / ".orch", home_state_dir(repo)
    if (repo / SPLIT_CFG).exists():
        log(f"{repo} already uses the split layout ({SPLIT_CFG})")
        if (legacy_state / "state.db").exists() and not (new_state / "state.db").exists():
            log(f"state still in {legacy_state}; moving it")
            if not dry_run:
                _move_state(repo, legacy_state, new_state, log)
        return 0
    if not (repo / LEGACY_CFG).exists():
        log(f"no {LEGACY_CFG} in {repo}: not an orchestrator repo"); return 2
    policy = tomllib.loads((repo / LEGACY_CFG).read_text())
    proj = policy["project"]
    src, main, integ = proj.get("source_root", "project-source"), proj.get("main_branch", "main"), \
        proj.get("integration_branch", "integration")
    db = legacy_state / "state.db" if (legacy_state / "state.db").exists() else None
    pid = _running_pid(legacy_state)
    if pid and not force:
        log(f"the orchestrator is running (pid {pid}); stop it first (or --force)"); return 1
    busy = _busy(db)
    if busy and not force:
        log("tasks are in progress or in review; let them finish (or --force):")
        for tid, st, title in busy:
            log(f"  {tid} [{st}] {title}")
        return 1
    head = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if head != main:
        log(f"the main checkout is on {head!r}; check out {main!r} first"); return 1
    if git(repo, "status", "--porcelain", "--untracked-files=no"):
        log("the main checkout has uncommitted changes; commit or stash them first"); return 1
    branches = _open_branches(repo, db)
    worktrees = [l.split(" ", 1)[1] for l in git(repo, "worktree", "list", "--porcelain").splitlines()
                 if l.startswith("worktree ") and Path(l.split(" ", 1)[1]).resolve() != repo]
    names = [p.name for p in repo.iterdir() if p.name not in (".git", ".orch")]
    plan = [f"  {old}/ -> {new}/" if (repo / old).is_dir() else f"  {old} -> {new}" for old, new in top_moves(names, src)]
    unreleased = git(repo, "diff", "--name-only", f"refs/heads/{main}", f"refs/heads/{integ}", check=False).splitlines()
    log(f"migrate-layout {repo}")
    log("moves:\n" + ("\n".join(plan) or "  (nothing to move)"))
    log(f"rewrite: {NEW.cfg('policy.toml')} (source_root=\"app\", org_root=\".ai-org\"), "
        f"{NEW.cfg('departments.toml')} globs -> tokens, .github workflows/scripts/CODEOWNERS, README.md paths, "
        "folder READMEs")
    log(f"branches: {main}, {integ}" + (", " + ", ".join(branches) if branches else ""))
    log(f"remove {len(worktrees)} worktree(s); state {legacy_state if db or legacy_state.exists() else '(none)'} -> {new_state}")
    if unreleased:
        log(f"note: {len(unreleased)} file(s) differ between {main} and {integ} (unreleased work). The next release "
            "merge may report rename conflicts for files that changed a lot since the last release; releasing "
            "before migrating avoids that.")
    if dry_run:
        log("dry run: nothing changed"); return 0

    # 1. worktrees go first (a branch checked out in a worktree cannot be checked out again); branches keep the work
    for w in worktrees:
        git(repo, "worktree", "remove", "--force", w, check=False)
    git(repo, "worktree", "prune", check=False)
    # 2. main, in the primary checkout
    int_pre = git(repo, "rev-parse", f"refs/heads/{integ}")
    main_pre = git(repo, "rev-parse", f"refs/heads/{main}")
    main_only = _main_only_changes(repo, main_pre, int_pre)
    done = []
    if apply_mapping(repo, src):
        done.append(main)
    main_new = git(repo, "rev-parse", f"refs/heads/{main}")
    tmp = Path(tempfile.mkdtemp(prefix="orch-migrate-"))
    try:
        # 3. integration
        wt = tmp / "integration"
        git(repo, "worktree", "add", "-q", "--detach", str(wt), int_pre)
        if apply_mapping(wt, src):
            done.append(integ)
        if main_new != main_pre and not main_only:
            # integration already holds everything main has: record main's migration as merged so the next release
            # (integration -> main) starts from a common migrated base instead of two independent rename sets
            git(wt, "merge", "-q", "-s", "ours", "--no-edit", "-m", f"chore: record the {main} layout migration", main_new)
        elif main_only:
            log(f"warning: {main} has {len(main_only)} change(s) integration does not ({', '.join(main_only[:5])}); "
                "the next release merge may conflict on moved files")
        int_new = git(wt, "rev-parse", "HEAD")
        git(repo, "update-ref", f"refs/heads/{integ}", int_new, int_pre)
        git(repo, "worktree", "remove", "--force", str(wt))
        # 4. open task branches
        for b in branches:
            wt = tmp / b.replace("/", "_")
            git(repo, "worktree", "add", "-q", str(wt), b)
            synced = subprocess.run(["git", *IDENT, "merge", "--no-edit", "-q", int_pre], cwd=wt,
                                    capture_output=True, text=True).returncode == 0
            if not synced:
                git(wt, "merge", "--abort", check=False)
            apply_mapping(wt, src)
            if synced and int_new != int_pre:
                git(wt, "merge", "-q", "-s", "ours", "--no-edit", "-m",
                    f"chore: record the {integ} layout migration", int_new)
            done.append(b + ("" if synced else " (could not sync with integration: conflicts are resolved on the "
                                                "task's next attempt)"))
            git(repo, "worktree", "remove", "--force", str(wt))
    finally:
        git(repo, "worktree", "prune", check=False)
        shutil.rmtree(tmp, ignore_errors=True)
    # 5. local state out of the repo
    if legacy_state.exists():
        _move_state(repo, legacy_state, new_state, log)
    log("migrated: " + ", ".join(done))
    log(f"state: {new_state}")
    try:
        from .engine import Orchestrator
        created = stale_reference_tasks(Orchestrator(repo))
        if created:
            log(f"created {len(created)} follow-up task(s) to update old path references: {', '.join(created)}")
    except Exception as e:  # never fail a finished migration on the follow-up scan
        log(f"note: stale-reference scan skipped ({e!r})")
    log("restart `orch`; tasks that were assigned recreate their worktrees.")
    return 0


def _main_only_changes(repo: Path, main: str, integ: str) -> list[str]:
    """Paths main changed since the merge base whose content integration does not have (blocks the ours-merge)."""
    base = git(repo, "merge-base", main, integ, check=False)
    if not base:
        return ["(no common history)"]
    out = []
    for p in git(repo, "diff", "--name-only", "--no-renames", base, main).splitlines():
        if git(repo, "rev-parse", "-q", "--verify", f"{main}:{p}", check=False) != \
                git(repo, "rev-parse", "-q", "--verify", f"{integ}:{p}", check=False):
            out.append(p)
    return out


def _move_state(repo: Path, old: Path, new: Path, log) -> None:
    wt = old / "worktrees"
    if wt.exists():
        for w in wt.iterdir():
            git(repo, "worktree", "remove", "--force", str(w), check=False)
        git(repo, "worktree", "prune", check=False)
        shutil.rmtree(wt, ignore_errors=True)
    new.mkdir(parents=True, exist_ok=True)
    for item in sorted(old.iterdir()):
        dest = new / item.name
        if dest.exists():
            log(f"  kept existing {dest}; left {item}")
            continue
        shutil.move(str(item), str(dest))
    db = new / "state.db"
    if db.exists():          # run transcripts moved with logs/
        con = sqlite3.connect(db)
        con.execute("UPDATE runs SET log_path = replace(log_path, ?, ?) WHERE log_path LIKE ?",
                    (str(old) + "/", str(new) + "/", str(old) + "/%"))
        con.commit()
        con.close()
    if not any(old.iterdir()):
        old.rmdir()


STALE = r"project-source/|(^|[^.a-z/-])(departments|shared|quality|reviews|vision-board)/"
HISTORICAL = [":!.ai-org/tasks", ":!.ai-org/vision-board", ":!.ai-org/departments/*/HISTORY.md",
              ":!.ai-org/departments/*/BOARD.md", ":!.ai-org/departments/*/LESSONS.md", ":!.ai-org/quality/test-reports",
              ":!.ai-org/reviews", ":!.ai-org/config", ":!.ai-org/departments/security/reports", ":!README.md",
              ":!.github/scripts", ":!.ai-org/quality/defects", ":!.ai-org/quality/traceability.md",
              ":!.ai-org/shared/knowledge-base/MEMORY.md", ":!**/README.md"]
MAPPING_NOTE = ("Old -> new: project-source/ -> app/; infrastructure/ -> app/infrastructure/; docs/ -> app/docs/; "
                "orchestration/ -> .ai-org/config/; PROJECT_*.md -> .ai-org/spec/; departments/ tasks/ vision-board/ "
                "quality/ reviews/ shared/ integration/ monitoring/ -> .ai-org/<same>/. Recompute relative paths "
                "(e.g. compose mounts like ../infrastructure/...) from each file's new location.")


def stale_reference_tasks(o) -> list[str]:
    """After a migration, agent-written files can still mention old paths. Create one task per owning department."""
    import collections
    out = git(o.repo, "grep", "-l", "-E", STALE, o.git.int_ref, "--", ".", *HISTORICAL, check=False)
    files = [l.split(":", 1)[1] for l in out.splitlines() if ":" in l]
    by: dict[str, list[str]] = collections.defaultdict(list)
    for f in files:
        owners = o.perm.owner_of(f) or ([o.perm.default_owner] if o.perm.default_owner and f.startswith(o.policy["project"]["source_root"] + "/") else [])
        by[owners[0] if owners else "project-management"].append(f)
    ids = []
    for dept, fs in sorted(by.items()):
        t = o.create_task(actor="orchestrator", title=f"Update references to the new repo layout ({dept})"[:160],
                          department=dept, stage="maintenance", risk="medium", complexity=2,
                          description=("The repository was migrated to the app/ + .ai-org/ layout. These files still "
                                       "reference old paths; update every path reference so it works in the new layout. "
                                       "Historical records are out of scope.\n" + MAPPING_NOTE + "\nFiles:\n" +
                                       "\n".join(f"- {f}" for f in fs)),
                          acceptance=["No listed file references a pre-migration path",
                                      "Relevant tests/commands still pass in the new layout"],
                          result={"paths": fs})
        if t:
            ids.append(t.id)
    return ids
