"""Creates the single organization repository for a project from its PLAN.md."""
from __future__ import annotations

import shutil
from pathlib import Path

from ..permissions.permissions import PermissionManager
from ..registry.registry import PKG_CONFIG, Registry

TPL = Path(__file__).parent / "templates"

DIRS = ["shared/requirements", "shared/contracts", "shared/specifications", "shared/approved-decisions",
        "shared/knowledge-base", "shared/interfaces", "quality/test-plans", "quality/test-cases",
        "quality/automated-tests", "quality/test-reports", "quality/defects", "quality/release-gates",
        "reviews", "integration", "monitoring", "infrastructure", "docs"]
BOARD = {
    "IDEAS.md": "# Ideas\n\nFree-form ideas from any department (submitted as proposals via the orchestrator).\n",
    "PROPOSALS.md": "# Proposals\n\n_none yet_\n",
    "DECISIONS.md": "# Decisions and approvals\n\n_none yet_\n",
    "RISKS.md": "# Risks\n\nThe official register is PROJECT_RISKS.md (owned by Product / PM).\n",
    "OPEN-QUESTIONS.md": "# Open questions\n\n_none yet_\n",
    "DISCUSSIONS.md": "# Inter-department messages\n\n_none yet_\n",
}
GITIGNORE = """.orch/
.env
*.env.local
__pycache__/
.venv/
node_modules/
dist/
.pytest_cache/
*.pyc
"""


def readme(name: str, plan_first_line: str, reg: Registry) -> str:
    rows = "\n".join(f"| `{d.id}` | {d.name} | {d.lead.title} | {len(d.specialists)} | {', '.join(f'`{g}`' for g in d.write[:3])} |"
                     for d in reg.departments.values())
    return f"""# {name} — AI organization

{plan_first_line}

This repository is the single source of truth for the project **and** the AI organization that builds it.
It is driven by the orchestrator (`orch`): departments of AI agents plan, build, test, review and integrate the
project under enforced ownership boundaries and quality gates.

## Layout
- `PROJECT_*.md` — official project specification (written in discovery, vision changes need human approval)
- `shared/requirements/PLAN.md` — the founder's original plan (authoritative input)
- `project-source/` — the product's source code
- `departments/<id>/` — each department's workspace
- `shared/` — approved contracts, specifications, decisions, knowledge base
- `quality/` — QA test plans, reports, defect register, traceability matrix
- `reviews/` — independent review records
- `vision-board/` — proposals, decisions, open questions, discussions
- `tasks/` — mirror of the orchestrator's task state
- `orchestration/` — department registry + policy for this project (human-owned)

## Branches
- `main` — released, human-approved
- `integration` — gated, integrated work (only the orchestrator's integration path writes here)
- `dept/<department>/<task>` — one branch per task, owned by one department

## Departments
| id | Department | Lead | Specialists | Owns (excerpt) |
|---|---|---|---|---|
{rows}

## Operating
```
orch status                 # progress, blockers, approvals
orch run [--milestone M1]   # execute ready work
orch approve <APR-id>       # human gates (vision, critical changes, budgets, releases)
orch dashboard              # http://127.0.0.1:8765
```
"""


def copy_default_skills(dest: Path) -> list[str]:
    """Copy the bundled skills (orchestrator/config/skills/*) into <org>/orchestration/skills/.
    Existing entries are left untouched so a project's own edits survive a re-init."""
    src, out, copied = PKG_CONFIG / "skills", dest / "orchestration" / "skills", []
    if not src.is_dir():
        return copied
    out.mkdir(parents=True, exist_ok=True)
    for item in sorted(src.iterdir()):
        target = out / item.name
        if target.exists() or item.name == "__pycache__":
            continue
        if item.is_dir():
            shutil.copytree(item, target)
        else:
            shutil.copy2(item, target)
        copied.append(item.name)
    return copied


def scaffold(dest: Path, plan: Path, name: str) -> Registry:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "orchestration").mkdir(exist_ok=True)
    for f in ("departments.toml", "policy.toml"):
        if not (dest / "orchestration" / f).exists():
            shutil.copy(PKG_CONFIG / f, dest / "orchestration" / f)
    copy_default_skills(dest)
    import tomllib
    src = tomllib.loads((dest / "orchestration" / "policy.toml").read_text())["project"]["source_root"]
    reg = Registry.load(dest / "orchestration" / "departments.toml", src=src)
    for d in DIRS:
        (dest / d).mkdir(parents=True, exist_ok=True)
        keep = dest / d / ".gitkeep"
        if not any((dest / d).iterdir()):
            keep.write_text("")
    (dest / src).mkdir(exist_ok=True)
    if not any((dest / src).iterdir()):
        (dest / src / ".gitkeep").write_text("")
    shutil.copy(plan, dest / "shared" / "requirements" / "PLAN.md")
    (dest / "vision-board").mkdir(exist_ok=True)
    for f, body in BOARD.items():
        if not (dest / "vision-board" / f).exists():
            (dest / "vision-board" / f).write_text(body)
    for d in reg.departments.values():
        wd = dest / "departments" / d.id
        wd.mkdir(parents=True, exist_ok=True)
        if not (wd / "README.md").exists():
            spec = "\n".join(f"- **{a.name}** — {a.title} (`{a.id}`){(': ' + a.focus) if a.focus else ''}" for a in d.specialists)
            (wd / "README.md").write_text(
                f"# {d.name}\n\nLead: **{d.lead.name}** — {d.lead.title} (`{d.lead.id}`)\n\n## Specialists\n{spec}\n\n"
                f"## Ownership (write scope)\n" + "\n".join(f"- `{g}`" for g in d.write) +
                ("\n\nExcluded: " + ", ".join(f"`{g}`" for g in d.exclude) if d.exclude else "") +
                f"\n\n## Defaults\n- Model tier: {d.tier}\n- Budget: ${d.budget_usd}\n- Risk floor: {d.min_risk}\n"
                + (f"- Gate role: {d.gate_role}\n" if d.gate_role else ""))
    gh = dest / ".github"
    (gh / "workflows").mkdir(parents=True, exist_ok=True)
    (gh / "scripts").mkdir(exist_ok=True)
    (gh / "ISSUE_TEMPLATE").mkdir(exist_ok=True)
    shutil.copy(TPL / "github" / "ownership_check.py", gh / "scripts" / "ownership_check.py")
    shutil.copy(TPL / "github" / "orch-policy.yml", gh / "workflows" / "orch-policy.yml")
    shutil.copy(TPL / "github" / "orch-tests.yml", gh / "workflows" / "orch-tests.yml")
    (gh / "CODEOWNERS").write_text(PermissionManager(reg).codeowners("@OWNER"))
    (gh / "pull_request_template.md").write_text(
        "## Task\nTask ID / department / milestone:\n\n## Change\n\n## Acceptance criteria verified\n- [ ]\n\n"
        "## Gates\n- [ ] Department tests\n- [ ] QA\n- [ ] Independent review\n- [ ] Security (if high/critical risk)\n")
    (gh / "ISSUE_TEMPLATE" / "defect.md").write_text(
        "---\nname: Defect\nabout: QA defect report\nlabels: defect\n---\n**Severity (P0-P4):**\n**Environment:**\n"
        "**Steps to reproduce:**\n**Expected:**\n**Actual:**\n**Evidence:**\n**Related requirement:**\n**Owning department:**\n")
    (gh / "ISSUE_TEMPLATE" / "proposal.md").write_text(
        "---\nname: Proposal\nabout: Vision Board proposal\nlabels: proposal\n---\n**Department:**\n**Problem:**\n"
        "**Recommendation:**\n**Evidence:**\n**Expected impact:**\n**Estimated cost:**\n**Risks:**\n**Dependencies:**\n")
    first = next((l.strip("# ").strip() for l in plan.read_text().splitlines() if l.strip()), name)
    if not (dest / "README.md").exists():
        (dest / "README.md").write_text(readme(name, first, reg))
    gi = dest / ".gitignore"
    if not gi.exists():
        gi.write_text(GITIGNORE)
    return reg
