# orchestrator — autonomous AI SDLC organization engine

Give it a `PLAN.md`. It creates one GitHub repository for the project, staffs an AI organization
(19 departments, ~190 named agents), turns the plan into an official specification, plans milestones, and builds
the project through enforced ownership boundaries and quality gates. You are the Project Owner: the supreme
authority above the whole organization.

```
python3 -m orchestrator build path/to/PLAN.md --dest ../MyProject --name "My Project" --github --yes
```

Zero runtime dependencies (Python ≥ 3.11 stdlib). Agents run as headless Claude Code sessions (`claude -p`),
so no API key is needed when Claude Code is logged in. `anthropic-api` and `mock` providers are included.

Docs: [User guide](docs/USER_GUIDE.md) · [Architecture](docs/ARCHITECTURE.md) · [Providers](docs/PROVIDERS.md) ·
[Skills](docs/SKILLS.md · [User stories (status)](docs/USER_STORIES.md)) · [Competitive analysis](docs/COMPETITIVE_ANALYSIS.md)

## Features

- **Pipeline**: init -> discovery (CPO writes `PROJECT_*.md`) -> per-project org design -> plan (milestones,
  owners, acceptance criteria, REQ refs, dependencies, paths) -> run -> milestone sign-off -> release.
- **Isolation**: per-task git worktree + branch `dept/<dept>/<task>`; OS sandbox (bubblewrap); tool and Bash
  allowlists; write scope enforced on the real diff (out-of-scope changes reverted, task rejected) and again in CI.
- **Gates by risk**: `dept_tests`, `qa` or combined `qa_review`, `review`, `security`, then `supervisor` or
  `human` merge approval. Gate departments cannot touch the implementation or gate their own work. Rejections go
  back to the owner with structured feedback; bounded attempts; never fake completion.
- **Human authority**: Inbox of everything waiting on you; approve / request changes / reject; notes on tasks,
  org-wide directives, answers to agent questions; stop, retry, hold; milestone sign-off; `review_level` and
  `merge_approval` (auto | supervisor | human). Every action audited.
- **Team memory**: lessons from gate rejections, agent learnings, human facts, retrieved per task.
- **Skills**: Claude-Code-format `SKILL.md` packs per department/agent with progressive disclosure; a default
  bundle (TDD, systematic debugging, verification, code review, planning, brainstorming, Impeccable UI design,
  ponytail) is copied into every new project.
- **Org design**: the Org Designer tailors departments and specialists per project; leads hire at runtime.
- **Scheduling**: parallel, path-aware (tasks with overlapping `paths` never run together), per-department caps,
  lead decomposition for complex tasks, in-place merge-conflict resolution.
- **GitHub sync**: PR per task, gate decisions as comments, issues for defects / requests / questions, issue
  intake (label `orch`), owner comment commands `/approve /changes /hold /unhold /stop /retry /answer /note`.
- **Safety and cost**: org and department budgets with in-flight reservations, per-call caps, watchdog (slow
  runs, rework loops, spend spikes pause the org, stale human items, stalls), provider usage-limit pause and
  auto-resume, crash recovery, notifications (ntfy / Discord / Slack / webhook).
- **Dashboard**: Mission Control, Human Review, Departments, Org Tree, Tasks, live Agent Logs, QA & Gates,
  Vision Board, Analytics, Tokens & Context.
- **Competitive intelligence**: scans GitHub and the web, proposes gaps and reusable OSS on the Vision Board.

## Commands

| | |
|---|---|
| `orch build PLAN.md --dest D --name N [--github] [--public] [--yes] [--milestones M1,M2] [--max-tasks N] [--continue-on-block]` | full pipeline, milestone by milestone |
| `orch init PLAN.md --dest D --name N [--github]` | scaffold the org repo only |
| `orch -C D github --name N [--public]` | create/connect GitHub repo, push, CODEOWNERS, branch protection |
| `orch -C D discover [--yes]` / `plan --milestones M2` / `run [--milestone M1] [--max-tasks N]` | individual phases (run resumes after a crash) |
| `orch -C D status [--tasks] [--json]` | progress, blockers, approvals, QA |
| `orch -C D review` | your Inbox: everything waiting on you |
| `orch -C D approve APR-x [--reject] [--note ...]` / `changes APR-x --note ...` | decide human items |
| `orch -C D task add/show/retry/unblock/cancel` | manual task control |
| `orch -C D release [--milestone M]` | release gate -> approval -> promote integration to main |
| `orch -C D scout [--now]` / `proposal list/accept/reject` | competitive scan, Vision Board |
| `orch -C D events [--task T-x]` | audit log |
| `orch -C D dashboard [--port 8765]` | live dashboard |

CLI commands for pause/resume, notes, directives, answers, memory and `skill add` are being added; today these
work through GitHub comment commands and the engine API (see the [User guide](docs/USER_GUIDE.md)).

(`orch` = `python3 -m orchestrator`, or `uv tool install -e .`)

## Layout

```
orchestrator/
  config/        departments.toml, policy.toml, skills/ (default bundle + THIRD_PARTY_NOTICES.md)
  core/          engine: scheduler, delegation, execution, gates, integration, recovery, budgets
  registry/      departments + named agents from config, runtime hires
  state/         SQLite store: tasks, events (audit), gates, usage, runs, approvals, notes, memory, defects, ...
  permissions/   write scopes, protected paths, CODEOWNERS
  workflow/      gate pipeline, integration guard, watchdog
  routing/       tiered model routing, complexity escalation, fallback
  context/       task-specific context selection with size limits
  human/         oversight actions (HumanControl), notifications
  memory/        team memory
  skills/        SKILL.md discovery and per-agent index
  orgdesign/     per-project org designer
  communication/ vision board + repo mirrors
  providers/     claude-cli, anthropic-api, mock
  gitops/        worktrees, branches, merges, GitHub (gh), GitHub sync
  dashboard/     stdlib HTTP server + UI
  scaffold/      org repo generator + CI templates
tests/           pytest suite (python3 -m pytest -q)
```

## Extending

Departments and specialists: `orchestration/departments.toml` in the project repo (write globs, tier, budget,
risk floor, tools, skills, optional `gate_role`). Gates, risk rules, routing, budgets, test commands, sandbox and
Bash allowlist: `orchestration/policy.toml`. Skills: [docs/SKILLS.md](docs/SKILLS.md). Model backends:
[docs/PROVIDERS.md](docs/PROVIDERS.md). More in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#where-to-extend).

## Known limits

- The bubblewrap sandbox confines writes to the task worktree and listed caches; agents can still read the host
  and use the network their tools allow. Use a dedicated VM for stronger isolation.
- Cost figures are list-price estimates reported by the provider; on a subscription they measure usage, not billing.
- Branch protection on private repos requires a paid GitHub plan; the CLI reports when it was not applied.
- One human Project Owner per project; multiple human roles are planned.

## License notes

Bundled third-party skills keep their licenses (MIT: obra/superpowers, DietrichGebert/ponytail; Apache-2.0:
pbakaus/impeccable). See `orchestrator/config/skills/THIRD_PARTY_NOTICES.md`.
