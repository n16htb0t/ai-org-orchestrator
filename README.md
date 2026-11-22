# orchestrator — an AI software company you run from a PLAN.md

Give it a `PLAN.md`. It creates one GitHub repository for the project, designs and staffs an AI organization for
it (19 departments, ~190 named agents such as "Rosa · Backend Architect"), turns the plan into an official
specification, plans milestones and builds the project through enforced ownership boundaries and quality gates.
**You are the Project Owner: the supreme authority above the whole organization.**

Goals: fast, parallel, token-efficient, honest (nothing is "done" unless verified), and always under human control.

## Quickstart

```bash
git clone <this repo> && cd orchestration          # Python >= 3.11, stdlib only; Claude Code logged in
python3 -m orchestrator build path/to/PLAN.md --dest ../MyProject --name "My Project" --github --yes
python3 -m orchestrator -C ../MyProject dashboard   # http://127.0.0.1:8765 — start at "Needs you"
```

`orch` = `python3 -m orchestrator` (or `uv tool install -e .` for an `orch` command). Agents run as headless
Claude Code sessions, so no API key is needed; other providers are optional.

### Drive it from Claude Code
```bash
python3 -m orchestrator -C ../MyProject claude-setup   # writes .mcp.json + /orch command into the project
cd ../MyProject && claude                              # approve the "orch" MCP server, then type /orch
```
19 MCP tools: status, tasks, inbox, approve, request changes, answer, note, directive, pause/resume, stop/retry,
unblock, override, add task, scout, memory, run in background.

## What it does

| Area | What you get |
|---|---|
| Pipeline | discovery (spec: `.ai-org/spec/PROJECT_*.md`) → org design for this project → milestone plans (owners, acceptance criteria, REQ refs, deps, file paths) → parallel build → gates → integration → your milestone sign-off → release (tag + GitHub Release) |
| Human authority | Inbox ("Needs you"); approve / request changes; notes on tasks, org-wide directives; agents ask you questions; pause, stop, retry, cancel, override any gate; revert a merged task; several humans with roles (owner, maintainer, reviewer, observer) |
| Quality | risk-based gates: department tests, CI checks, QA (or combined QA+review), independent review, security, supervisor or human merge approval; tamper check between gating and merge; honest defect lifecycle (P0–P4) and traceability matrix |
| Isolation | git worktree + branch per task; bubblewrap OS sandbox (writes only to the task, secrets like `~/.ssh` hidden); write scope enforced on the real diff and in CI; gate agents cannot change the implementation or gate their own work |
| Speed and cost | multi-agent sized to the machine by default (`max_parallel = "auto"`: ~1 agent per CPU core within RAM, half of that per department; new agents wait while the machine is overloaded), path-aware scheduling (tasks touching the same files never run together; footprints predicted from the plan or the task text), in-place conflict resolution, risk-tiered models, optional money budgets (`[budgets] enabled`, off by default) with in-flight reservations, cost forecast, provider usage-limit pause/auto-resume, watchdog (slow runs, rework loops, spend spikes, stale approvals) |
| Learning | team memory (lessons from rejections, agent learnings, your facts), skills per department (Superpowers TDD/debugging/verification, Impeccable UI, Ponytail lean code), runtime hiring of specialists |
| GitHub | PR per task with gate decisions as comments, issues for defects / questions / requests, issue intake (label `orch`), comment commands `/approve /changes /hold /unhold /stop /retry /answer /note` (per role), releases |
| Providers | Claude Code (default), any OpenAI-compatible API (OpenAI, Ollama, OpenRouter, Groq, Gemini…), Codex / Gemini / OpenCode / Aider CLIs; per-department provider and failover |
| Insight | dashboard: Needs you, Live agents with transcripts, Showcase (research reports, code diffs), Tasks (tree / graph / table), Org chart, Departments, Quality, Costs & context, Memory & skills |
| Benchmark | `orch eval`: builds reference plans end to end and scores them with hidden tests |

## Commands (`orch -C <project> …`)

| Command | Purpose |
|---|---|
| `build PLAN.md --dest D --name N [--github] [--yes] [--milestones M1,M2]` | full pipeline, milestone by milestone |
| `status [--tasks]` · `review` · `questions` · `forecast [--milestone M]` · `events [--task T]` | see what's happening and what waits on you |
| `approve APR [--note]` · `changes APR --note` · `answer APR "…"` · `override T` | decide |
| `note T "…" [--restart]` · `directive add/list/remove` · `memory add/list` | steer |
| `pause` · `resume` · `stop T` · `retry T` · `unblock T` · `cancel T` · `revert T --reason` | control |
| `plan --milestones M2` · `run [--milestone M] [--no-wait]` · `task add/show` · `release` | plan and run |
| `staff` · `skill add PATH --department D` · `skill list/assign` | shape the organization |
| `scout [--now]` · `proposal list/accept/reject` | competitive intelligence → Vision Board |
| `dashboard [--port 8765]` · `mcp` · `claude-setup [--global]` · `github --name N` · `eval` | interfaces |

Global options: `-C <project>` (or `$ORCH_REPO`), `--as <human>` (or `$ORCH_AS`) to act as another configured human.

## Docs
[User guide](docs/USER_GUIDE.md) (solo developer and team) · [Architecture](docs/ARCHITECTURE.md) ·
[Providers](docs/PROVIDERS.md) · [Skills](docs/SKILLS.md) · [User stories with status](docs/USER_STORIES.md) ·
[Competitive analysis](docs/COMPETITIVE_ANALYSIS.md)

## Configuration
Per project, in the project repo: `.ai-org/config/departments.toml` (departments, agents, write scopes, skills,
budgets) and `.ai-org/config/policy.toml` (gates, risk rules, human roles, merge approval, providers and routing,
budgets, sandbox, GitHub, notifications, watchdog).

## Known limits
- The OS sandbox needs Linux + bubblewrap; elsewhere only the diff-based write enforcement applies.
- Providers other than Claude Code are tested against fakes, not yet against live endpoints.
- Branch protection on private repos needs a paid GitHub plan; CI runs only if GitHub Actions can run for the repo.
- The dashboard acts as the Project Owner (per-person dashboard logins are not built yet; roles apply in CLI/GitHub).
- Cost figures are provider list-price estimates; on a subscription they measure usage, not billing.

## License notes
Bundled third-party skills keep their licenses (MIT: obra/superpowers, DietrichGebert/ponytail; Apache-2.0:
pbakaus/impeccable). See `orchestrator/config/skills/THIRD_PARTY_NOTICES.md`.
