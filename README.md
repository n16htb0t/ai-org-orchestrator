# orchestrator — autonomous AI SDLC organization engine

Give it a `PLAN.md`. It creates one GitHub repository for the project, staffs an AI organization
(18 departments, 165 specialist agents), turns the plan into an official specification, plans milestones,
and builds the project through enforced ownership boundaries and quality gates.

```
python3 -m orchestrator build path/to/PLAN.md --dest ../MyProject --name "My Project" --github --yes
```

Zero runtime dependencies (Python ≥ 3.11 stdlib). Agents run as headless Claude Code sessions (`claude -p`),
so no API key is needed when Claude Code is logged in. `anthropic-api` and `mock` providers are included.

## Pipeline
1. **init** — scaffold the org repo (`orchestration/`, `departments/*`, `shared/`, `quality/`, `reviews/`,
   `vision-board/`, `tasks/`, `project-source/`, `.github/` with CODEOWNERS, ownership CI, templates), git
   `main` + `integration` branches, optional private GitHub repo with branch protection.
2. **discover** — the CPO agent writes the eight `PROJECT_*.md` files from the plan. Touching
   `PROJECT_VISION.md` is critical risk → human gate (`--yes` = pre-authorized by you).
3. **plan** — the Project Manager produces department-level tasks per milestone (owners, acceptance criteria,
   REQ refs, dependencies, risk, complexity). Duplicates are dropped; unknown departments rejected.
4. **run** — the scheduler executes ready tasks in parallel. Per task:
   - complexity ≥ 4 → department lead decomposes into specialist subtasks (depth/count limits)
   - specialist agent works in its own git worktree on `dept/<dept>/<task>`
   - **permission enforcement on the real diff**: writes outside the department's globs are reverted and the
     task is rejected back to its owner (CI re-checks the same rule on GitHub)
   - gates by effective risk: `dept_tests` → `qa` → `review` → `security` → `human`
     (QA/Reviewer/Security are separate departments, cannot touch the implementation, cannot gate their own work)
   - rejection → owner gets structured feedback; bounded attempts; then escalation, never fake completion
   - integration (merger path only): verifies every gate passed for this attempt and nothing but gate
     artifacts changed since, merges, runs integration tests, fast-forwards `integration`
5. **release** — automated release gate (no open P0/P1, all tasks done) + human approval → `main`.

## Commands
| | |
|---|---|
| `orch build PLAN.md --dest D --name N [--github] [--yes] [--milestones M1,M2]` | full pipeline |
| `orch -C D status [--tasks] [--json]` | progress, blockers, approvals, QA |
| `orch -C D run [--milestone M1] [--max-tasks N]` | execute ready work (resumes after crash) |
| `orch -C D plan --milestones M2` | plan more milestones |
| `orch -C D approve APR-xxxx [--reject]` | human gates: vision, critical changes, budgets, releases |
| `orch -C D task add/show/retry/unblock/cancel` | manual task control |
| `orch -C D events [--task T-x]` | audit log |
| `orch -C D dashboard [--port 8765]` | live dashboard |
| `orch -C D release` | request promotion integration → main |

(`orch` = `python3 -m orchestrator`, or `uv tool install -e .`)

## Layout
```
orchestrator/
  config/        departments.toml (registry), policy.toml (gates, routing, budgets, limits)
  core/          engine (scheduler, delegation, execution, integration, recovery), models
  registry/      departments + agents from config
  state/         SQLite store: tasks, events (append-only audit), gates, usage, defects, approvals, proposals
  permissions/   glob ownership, protected paths, CODEOWNERS generation
  workflow/      gate pipeline + integration guard
  routing/       tiered model routing, complexity escalation, fallback
  context/       task-specific context selection with hashing cache and size limits
  communication/ vision board + repo mirrors (tasks/, quality registers)
  providers/     claude-cli, anthropic-api, mock
  gitops/        worktrees, branches, merges, GitHub (gh)
  dashboard/     metrics + stdlib HTTP server + UI
  scaffold/      org repo generator + CI templates
tests/           27 tests: isolation, gates, rejection loop, QA independence, tamper detection, decomposition,
                 dependencies, retries, budgets, human gate, recovery, dashboard, release, CI ownership check
```

## Extending
Add a department or specialist to `orchestration/departments.toml` in the project repo (write globs, tier,
budget, risk floor, tools, optional `gate_role`). Gate pipelines, risk rules, routing tiers, budgets, test
commands and Bash allowlist live in `orchestration/policy.toml`.

## Known limits
- Agent Bash runs on the host. Post-hoc diff enforcement covers the repo; it does not sandbox writes outside it.
  The Bash allowlist and `acceptEdits` mode limit that surface. Use a container/VM for stronger isolation.
- Cost figures are list-price estimates reported by Claude Code; on a subscription they measure usage, not billing.
- Branch protection on private repos requires a paid GitHub plan; the CLI reports when it was not applied.
