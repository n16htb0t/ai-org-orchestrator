#!/usr/bin/env python3
"""CI enforcement of department ownership (independent of the orchestrator process).

Branch `dept/<department>/<task>` may only change paths that department owns (<cfg>/departments.toml).
`orch/system` may only change orchestrator-owned registers. Governance paths may never change on agent branches.
The layout is read from policy.toml: .ai-org/config/policy.toml (split layout: product in app/, orchestration history
in .ai-org/) or orchestration/policy.toml (legacy layout: everything at the repo root)."""
import os, re, subprocess, sys, tomllib

TASK_FOLDERS = ["backlog", "assigned", "in-progress", "blocked", "review", "rejected", "completed"]
QUALITY = ["test-plans", "test-cases", "automated-tests", "test-reports", "defects", "release-gates"]
SHARED = ["requirements", "contracts", "specifications", "approved-decisions", "knowledge-base", "interfaces"]


def layout():
    """(policy, tokens) — mirrors orchestrator/core/layout.py (this script runs in CI without the orchestrator)."""
    path = ".ai-org/config/policy.toml" if os.path.exists(".ai-org/config/policy.toml") else "orchestration/policy.toml"
    policy = tomllib.load(open(path, "rb"))
    proj = policy["project"]
    org_root = str(proj.get("org_root", "")).strip("/")
    org = f"{org_root}/" if org_root else ""
    return policy, {"src": str(proj.get("source_root", "project-source")).strip("/"), "org": org,
                    "spec": f"{org}spec/" if org_root else "", "cfg": f"{org}config/" if org_root else "orchestration/"}


def expand(g, t):
    for k, v in t.items():
        g = g.replace("{" + k + "}", v)
    return g


def governance(t):
    o, cfg = t["org"], t["cfg"]
    system = [f"{o}tasks/**", f"{o}vision-board/**", f"{o}quality/defects/**", f"{o}quality/traceability.md",
              f"{o}departments/*/HISTORY.md", f"{o}departments/*/BOARD.md", f"{o}departments/*/LESSONS.md",
              f"{o}shared/knowledge-base/MEMORY.md", f"{cfg}departments.toml"]
    protected = [f"{cfg}**", ".github/CODEOWNERS", ".github/workflows/orch-*.yml", ".github/scripts/**",
                 f"{o}vision-board/**", f"{o}tasks/**", ".orch/**", f"{o}departments/*/HISTORY.md",
                 f"{o}departments/*/BOARD.md", f"{o}departments/*/LESSONS.md", f"{o}shared/knowledge-base/MEMORY.md",
                 f"{o}quality/defects/**", f"{o}quality/traceability.md"]
    if o:   # split layout: top-level folder guides are human/orchestrator-owned; nested READMEs belong to the
            # department that owns the folder (same rule as the engine's Layout.protected)
        dirs = [t["src"], o.rstrip("/"), f"{o}spec", f"{o}departments", f"{o}vision-board", f"{o}quality", f"{o}reviews",
                f"{o}shared", f"{o}integration", f"{o}monitoring"]
        protected += [f"{d}/README.md" for d in dirs]
    return protected, system


def rx(glob):
    out, i = [], 0
    while i < len(glob):
        if glob.startswith("**/", i): out.append("(?:.*/)?"); i += 3
        elif glob.startswith("**", i): out.append(".*"); i += 2
        elif glob[i] == "*": out.append("[^/]*"); i += 1
        elif glob[i] == "?": out.append("[^/]"); i += 1
        else: out.append(re.escape(glob[i])); i += 1
    return re.compile("^" + "".join(out) + "$")


def match(p, globs):
    return any(rx(g).match(p) for g in globs)


def main():
    branch = os.environ.get("GITHUB_HEAD_REF") or os.environ.get("GITHUB_REF_NAME", "")
    base = os.environ.get("GITHUB_BASE_REF") or "integration"
    subprocess.run(["git", "fetch", "-q", "origin", base], check=False)
    diff = subprocess.run(["git", "diff", "--name-only", f"origin/{base}...HEAD"], capture_output=True, text=True)
    files = [f for f in diff.stdout.splitlines() if f]
    policy, tok = layout()
    PROTECTED, SYSTEM = governance(tok)
    depts = {d["id"]: d for d in tomllib.load(open(tok["cfg"] + "departments.toml", "rb"))["department"]}
    bad = []
    m = re.match(r"^dept/([^/]+)/", branch)
    if m:
        d = depts.get(m.group(1))
        if not d:
            print(f"unknown department in branch {branch}"); return 1
        write = [expand(g, tok) for g in d.get("write", [])]
        excl = [expand(g, tok) for g in d.get("exclude", [])]
        gate_paths = []
        for other in depts.values():
            if other.get("gate_role"):
                gate_paths += [expand(g, tok) for g in other.get("write", [])]
        gate_paths += [expand(g, tok) for g in depts.get("merger-integration", {}).get("write", [])]
        for f in files:
            own = match(f, write) and not match(f, excl) and not match(f, PROTECTED)
            if match(f, PROTECTED) or (not own and not match(f, gate_paths)):
                bad.append(f)
    elif branch == "orch/system":
        bad = [f for f in files if not match(f, SYSTEM)]
    elif branch == "integration" and base == "main":
        bad = []
    else:
        print(f"non-agent branch {branch}: human change, CODEOWNERS review applies")
    if bad:
        print("Ownership violation on", branch); [print("  -", f) for f in bad]
        return 1
    print(f"ownership ok: {branch} ({len(files)} files)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
