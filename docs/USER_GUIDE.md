# User guide

`orch` = `python3 -m orchestrator` (or `uv tool install -e .`). Every command except `build`/`init` takes
`-C <org repo>` (default: current directory).

Status markers in this guide: **(planned)** = designed but not in the code yet; **(in progress)** = being
added right now, check `orch --help`.

---

## Part 1 — Solo developer

### Quickstart

```
orch build PLAN.md --dest ../MyProject --name "My Project" --github --yes
```

- `--dest`/`--name`: where and what to create. The org repo keeps the product and the organization apart:
  `app/` is the product only (code, tests, `infrastructure/`, `docs/`); `.ai-org/` is the orchestration history
  (`spec/PROJECT_*.md`, `config/` = departments.toml + policy.toml + skills, `departments/`, `tasks/`,
  `vision-board/`, `quality/`, `reviews/`, `shared/`, `integration/`, `monitoring/`, each with a README saying who
  writes it). Local runtime state (database, logs, worktrees, run.log) lives in `~/.orch/projects/<name>-<hash>/`
  (`ORCH_HOME` overrides `~/.orch`). `--layout legacy` keeps the old flat layout (`.ai-org/config/`, `project-source/`,
  everything at the root); `orch migrate-layout [--dry-run]` moves an existing legacy repo (and its `.orch/` state)
  to the new layout on main, integration and every open task branch.
- `--github`: create a private GitHub repo, push, protect branches (branch protection on private repos needs a
  paid plan; the CLI tells you if it was not applied). `--public` for a public repo.
- `--yes`: you pre-authorize the discovery/vision gate. Without it, discovery stops and waits for your approval.
- `--milestones M1,M2` to limit scope, `--max-tasks N` to cap a run, `--continue-on-block` to keep going.

`build` = init -> discovery (CPO writes `.ai-org/spec/PROJECT_*.md`) -> plan (Project Manager) -> run, milestone by milestone.
With `milestone_signoff = true` (default) it stops after each milestone until you sign it off. Rerun the same
command (or `orch -C ../MyProject run`) to resume; state survives crashes.

Requirements: Python 3.11+, `git`, Claude Code logged in (`claude -p`), `bwrap` for the sandbox
(`[sandbox] enabled`), `gh` logged in for GitHub sync.

### Watching: dashboard

```
orch -C ../MyProject dashboard          # http://127.0.0.1:8765
```

Pages: Mission Control (live agents, approvals, milestones, blockers, activity), **Human Review** (your inbox),
Departments, Org Tree, Tasks, Agent Logs (live transcripts), QA & Gates, Vision Board, Analytics,
Tokens & Context. Write actions (approve/reject, proposals) need the per-process token the server prints.

### Your Inbox

Everything waiting on you is a pending approval: vision, task gate (human review), milestone sign-off,
release, budget, org change, agent question.

```
orch review                         # the inbox, with gate history per item
orch approve APR-xxxx [--note ...]  # approve
orch changes APR-xxxx --note "..."  # request changes: the note goes back to the team as feedback
orch approve APR-xxxx --reject      # reject
```

The dashboard Human Review page and GitHub comments (`/approve`, `/changes <text>`) do the same.

### Steering agents

| Action | Effect | How today |
|---|---|---|
| Note on a task | added to the task prompt as highest-priority instructions | GitHub `/note <text>`; `orch note T "text" [--restart]`; MCP `orch_note`; dashboard task drawer |
| Directive (org-wide) | added to every agent's system prompt | `orch directive add|list|remove`; MCP `orch_directive_add`; dashboard |
| Answer a question | agents put decisions that are yours in `questions`; blocking ones wait | GitHub `/answer <text>`; `orch questions` / `orch answer APR "text"`; MCP `orch_answer`; dashboard Inbox |
| Team fact | stored in team memory, retrieved for relevant tasks | `orch memory add "text" [--department D]`; MCP `orch_memory_add`; dashboard |

Agents state the default they assumed for non-blocking questions and keep working.
Before a question reaches you, the asking department's lead (strong model) screens it: technical matters (tooling,
test data, file locations, retry counts, anything the spec settles) are answered by the lead and the agent continues
without you; every answer is recorded as a `question_answered_by_lead` event and a note on the task. Only genuine
owner decisions reach your Inbox, rewritten with context, 2-4 options and the lead's recommendation. Turn screening
off with `[human] question_triage = false`.

### Stop, pause, retry

- Stop one task: GitHub `/stop` (kills the running agent; the task is blocked). `/retry` resets attempts.
- Locally: `orch task retry|unblock|cancel T-xxxx`, `orch task show T-xxxx`.
- Pause the whole org: the watchdog pauses automatically on a spend spike (`max_spend_per_15min_usd`) and the
  provider usage-limit pause resumes on its own. Manual: `orch pause` / `orch resume` (also MCP and dashboard).
- `/hold` keeps a passed task from merging until `/unhold`.

### Approvals that matter

- `[human] review_level` (default `critical`): tasks at or above this effective risk wait for you.
- `[human] merge_approval`: `auto` (merge when gates pass), `supervisor` (default; an Integration Supervisor
  agent checks scope creep, missing tests, leftovers), `human` (every merge waits for you).
- Effective risk = max(task risk, department floor, `[[risk_rules]]` on the changed files). Touching
  `.github/` or `PROJECT_VISION.md` is always critical.

### Releases

```
orch release [--milestone M1]     # automated gate: no open P0/P1, no unfinished tasks -> release approval
orch approve APR-xxxx             # promotes integration -> main and pushes
```

GitHub tag + Release notes are created when you approve the release (`orch approve <APR>`).

### Common recipes

| Goal | Do |
|---|---|
| Add work by hand | `orch task add --title ... --department backend --acceptance "..." [--risk high]` |
| Add work from GitHub | open an issue with label `orch` (+ `dept:<id>`); it becomes a task |
| Plan the next milestone | `orch plan --milestones M2` then `orch run --milestone M2` |
| See why a task failed | `orch task show T-x`, `orch events --task T-x`, dashboard Agent Logs |
| Competitor / OSS scan | `orch scout --now`; decide with `orch proposal list|accept|reject` |
| Cheaper runs | lower tiers in `[routing.tiers.*]`, keep `medium = ["dept_tests","qa_review"]`, `merge_approval = "auto"` |
| Stricter runs | `review_level = "high"`, `merge_approval = "human"` |
| Add a skill | see SKILLS.md |

---

## Part 2 — Company / team

### Roles

- **Project Owner & Main Reviewer** (`[human]` in `policy.toml`): supreme authority. Sits above the Project
  Manager. Can approve, reject, request changes, hold, stop, override, sign off milestones and releases.
  Only the GitHub handle in `[human] handle` is obeyed in comments; while it is empty, comment commands and
  issue intake are ignored.
- **Departments**: 19 by default (product, architecture, backend, frontend, QA, reviewer, security, DevOps, ...),
  each with a lead and specialists, a write scope, a tier, a budget and a risk floor.
- **Gates**: QA, Independent Reviewer and Security are separate departments; nobody gates their own work.
- **Multiple humans** with different roles (e.g. security approver, product approver): **(planned)**. Today
  there is one Project Owner; others can still comment on GitHub, but only the owner's commands apply.

### Governance settings (`.ai-org/config/policy.toml`)

| Setting | Meaning |
|---|---|
| `[human] review_level` | risk level from which tasks need your review |
| `[human] merge_approval` | `auto` / `supervisor` / `human` |
| `[human] milestone_signoff` | each milestone waits for sign-off |
| `[gates]` | gate pipeline per risk level |
| `[[risk_rules]]` | path regex -> minimum risk |
| `[budgets]` | `enabled` (default false: no money limits at all); when true: `total_usd` org ceiling (crossing it blocks work and requests approval), per-call caps per tier, reservations while a call is in flight |
| `[watchdog]` | slow-run, rework, spend-spike, stale-human and stall thresholds |
| `[org]` | Org Designer after discovery, auto-apply, runtime hires |
| `[execution]` | parallelism (`max_parallel = "auto"` sizes to this machine: ~1 agent per CPU core, ~2.5 GB RAM each, capped by `max_parallel_cap`; `max_parallel_per_department = "auto"` = half; `adaptive_parallelism` pauses new agents while load or memory is too high; `parallel_unknown_footprint` = true: tasks without a predictable file footprint also run together; set false for one-at-a-time per department), attempts, timeouts, delegation depth, network wait |

Department budgets live in `departments.toml` (`budget_usd`).

### Audit trail

Every state change, gate decision, human action and GitHub command is an `events` row
(`orch events [--task T-x]`, dashboard). Gate records keep reviewer, decision, commit sha and notes per attempt.
Usage (tokens, cost, duration) is recorded per agent call. Cost figures are list-price estimates.

### GitHub as source of truth

- One repo per project; `main` (released), `integration` (gated), one PR per task branch.
- Gate decisions appear as PR comments signed by the agent; defects, cross-department requests and agent
  questions are issues (labels `orch`, `dept:<id>`, `P0..P4`, kind).
- `.github/CODEOWNERS` is generated from department write scopes with the owner's handle (`orch github`).
  The `ownership` CI check re-enforces write scopes; branch protection requires it.

### Owner comment commands

Comment on a task PR (or its issue). Only comments by `[human] handle` are obeyed; set it in
`.ai-org/config/policy.toml` first.

| Command | Effect |
|---|---|
| `/approve` | approve the pending human gate; also releases a hold |
| `/changes <text>` | reject the pending gate with your note, or (no pending gate) add the note and restart the task |
| `/hold` | do not merge this task until `/unhold` |
| `/unhold` | release the hold |
| `/stop` | stop the running agent; task becomes blocked |
| `/retry` | retry the task with attempts reset |
| `/answer <text>` | (on a question issue) answer the agent's question |
| `/note <text>` | add an instruction to the task |

### Notifications

`[notify] url` (or env `ORCH_NOTIFY_URL`) with `kind = ntfy | discord | slack | webhook`; `events` selects
`question`, `approval`, `failed`, `milestone`, `quota`, `org`. Failures never stop work.

### Rollout tips for teams

- Start with `merge_approval = "human"` and `review_level = "high"`; relax once the gates earn trust.
- Keep `.ai-org/config/` human-owned (it is: agents cannot write it).
- Put shared conventions in a skill or a directive rather than repeating them in tasks.
- Run on a dedicated machine or VM: the bubblewrap sandbox confines writes, but agents can still read the host.
