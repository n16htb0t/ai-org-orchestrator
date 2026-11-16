#!/usr/bin/env python3
"""CI enforcement of department ownership (independent of the orchestrator process).

Branch `dept/<department>/<task>` may only change paths that department owns (orchestration/departments.toml).
`orch/system` may only change orchestrator-owned registers. Governance paths may never change on agent branches."""
import os, re, subprocess, sys, tomllib

PROTECTED = ["orchestration/**", ".github/CODEOWNERS", ".github/workflows/orch-*.yml", ".github/scripts/**",
             "vision-board/**", "tasks/**", ".orch/**", "departments/*/HISTORY.md", "departments/*/BOARD.md",
             "departments/*/LESSONS.md", "shared/knowledge-base/MEMORY.md", "quality/defects/**", "quality/traceability.md"]
SYSTEM = ["tasks/**", "vision-board/**", "quality/defects/**", "quality/traceability.md",
          "departments/*/HISTORY.md", "departments/*/BOARD.md", "departments/*/LESSONS.md",
          "shared/knowledge-base/MEMORY.md", "orchestration/departments.toml"]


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
    policy = tomllib.load(open("orchestration/policy.toml", "rb"))
    src = policy["project"]["source_root"]
    depts = {d["id"]: d for d in tomllib.load(open("orchestration/departments.toml", "rb"))["department"]}
    bad = []
    m = re.match(r"^dept/([^/]+)/", branch)
    if m:
        d = depts.get(m.group(1))
        if not d:
            print(f"unknown department in branch {branch}"); return 1
        write = [g.replace("{src}", src) for g in d.get("write", [])]
        excl = [g.replace("{src}", src) for g in d.get("exclude", [])]
        gate_paths = []
        for other in depts.values():
            if other.get("gate_role"):
                gate_paths += [g.replace("{src}", src) for g in other.get("write", [])]
        gate_paths += [g.replace("{src}", src) for g in depts.get("merger-integration", {}).get("write", [])]
        for f in files:
            own = match(f, write) and not match(f, excl) and not match(f, PROTECTED)
            if not own and not match(f, gate_paths):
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
