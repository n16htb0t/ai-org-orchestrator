# Architecture

The orchestrator is a single Python (stdlib-only) process that runs an AI organization against one
**organization repository**: departments of agents plan, build, test, review and integrate a project under
ownership boundaries and quality gates, with a human Project Owner above everyone.

## Data flow

```
  Human (Project Owner)
   |  CLI `orch ...`      dashboard (HTTP, 127.0.0.1)      GitHub comments /approve /hold ...
   |  (MCP server: orch mcp)        |                                |
   v                               v                                v
 +-----------------------------------------------------------------------------------+
 | Orchestrator (core/engine.py)                                                     |
 |   HumanControl (pause/stop/notes/directives/answers)   Watchdog (tick)            |
 |   GitHubSync.poll() -> owner commands, issue intake                               |
 |                                                                                   |
 |   scheduler loop: ready() -> _can_start() [deps, per-dept cap, path overlap]      |
 |        |                                                                          |
 |        v                                                                          |
 |   execute(task) --complexity>=4--> decompose() by dept lead -> subtasks           |
 |        |                                                                          |
 |        v                                                                          |
 |   execute_work(): git worktree on dept/<dept>/<task>                              |
 |        system prompt = ORG_RULES + role + directives + skills index               |
 |        user prompt   = task + context + human notes + team memory                 |
 |        Provider.run(AgentCall) --(bwrap sandbox)--> AgentResult                   |
 |        write-scope check on the real diff (out-of-scope files reverted -> reject) |
 |        |                                                                          |
 |        v                                                                          |
 |   GatePipeline.run(): dept_tests -> qa | qa_review -> review -> security          |
 |                       -> supervisor | human        (by effective risk + policy)   |
 |        | reject -> feedback to owner, lesson to memory, bounded attempts          |
 |        v                                                                          |
 |   integrate(): hold check -> verify gates for this attempt -> merge integration   |
 |                into worktree (conflicts resolved in place) -> integration tests   |
 |                -> fast-forward `integration` -> PR/issue updates                  |
 +-----------------------------------------------------------------------------------+
        |                      |                           |
        v                      v                           v
  ~/.orch/.../state.db      git: main / integration /    GitHub: PR per task, issues,
  audit + state             dept/<dept>/<task> worktrees  owner commands (gh CLI)
```

Release: `orch release` checks the automated release gate (no open P0/P1, no unfinished tasks) and creates a
`release` approval; approving it promotes `integration` to `main` and pushes.

## Components

| Package | Responsibility |
|---|---|
| `cli.py` | `orch` commands (init, build, discover, plan, run, status, review, approve, changes, release, task, scout, proposal, events, dashboard, github) |
| `core/engine.py` | `Orchestrator`: scheduling, delegation, execution, gates, integration, recovery, budgets |
| `registry/` | departments and agents from `departments.toml`, persistent agent names, runtime hires |
| `permissions/` | write-scope globs, protected paths, CODEOWNERS generation |
| `workflow/gates.py` | gate pipeline per risk, self-approval guard, integration guard |
| `workflow/watchdog.py` | supervision loop: slow runs, rework loops, spend spikes (pauses), stale human items, stalls |
| `routing/` | tiers (cheap/standard/strong), per-kind overrides, complexity escalation, fallback model |
| `context/` | task-specific context selection with size limits and hashing |
| `providers/` | `Provider.run(AgentCall) -> AgentResult`: `claude-cli`, `anthropic-api`, `mock` (see PROVIDERS.md) |
| `gitops/` | git worktrees/branches/merges (`git.py`), `gh` wrapper (`github.py`), GitHub sync (`sync.py`) |
| `human/` | `HumanControl` (oversight actions, all audited), `Notifier` (ntfy/Discord/Slack/webhook) |
| `memory/` | team memory: lessons from rejections, agent `learnings`, human facts; token-overlap retrieval |
| `skills/` | SKILL.md discovery and per-agent index (see SKILLS.md) |
| `orgdesign/` | per-project Org Designer: proposes department/specialist changes after discovery |
| `communication/` | Vision Board and repo mirrors (`tasks/`, quality registers, LESSONS.md) |
| `dashboard/` | stdlib HTTP server + single-page UI; write actions need a per-process token |
| `scaffold/` | generates the org repo (layout, CI templates, CODEOWNERS, default skills) |

## State (`~/.orch/projects/<id>/state.db`)

| Table | Contents |
|---|---|
| `tasks` | every task: department, agent, milestone, stage, status, risk, complexity, acceptance, deps, attempts, branch, feedback, result |
| `events` | append-only audit log (who did what, when) |
| `gates` | one row per gate run: attempt, gate, reviewer, decision, commit sha, notes |
| `usage` | tokens, cache, cost, duration per agent call |
| `runs` | live/finished agent runs with transcript path (dashboard Agent Logs) |
| `approvals` | human items: vision, gate, milestone, release, budget, org, question |
| `notes` | human notes on tasks and org-wide directives |
| `memory` | team memory entries (department, source, kind, text, uses) |
| `defects`, `proposals`, `messages`, `integrations` | QA defect register, Vision Board, inter-department requests, merge attempts |
| `kv` | small flags: pause state, holds, GitHub cursors, watchdog alerts |

Task lifecycle: `backlog -> assigned -> in_progress -> review -> completed`, with `delegated`, `blocked`
(human/budget/hold), `rejected` (returns to owner), `failed` (attempts exhausted), `cancelled`.

## Git model

- `main`: released, human-approved. `integration`: gated work; only the integration path writes it.
- One branch and worktree per task: `dept/<department>/<task>`. Removed after a successful merge.
- On a merge conflict the task returns to its owner with the conflicted files and resolves them in place
  (`CONFLICT_TAIL`); this does not count as a failed attempt. Gates then run again.
- GitHub CI re-checks the ownership rule (`.github/scripts/ownership_check.py`) on every task branch.

## Isolation

1. The agent's cwd is its worktree. Per-department tool allowlist. Bash limited to command prefixes in
   `[agent_bash_allow]`. Hard USD budget and timeout per call.
2. OS sandbox (`[sandbox]`, bubblewrap): `/` read-only, private `/tmp`, writable only the worktree and listed
   caches. The state DB, other worktrees and the main checkout cannot be written.
3. After the run, the orchestrator diffs the worktree and reverts anything outside the department's write scope.

Gate departments (QA, Reviewer, Security) cannot modify the implementation and cannot gate their own work.

## Human authority

Human items are rows in `approvals`. The Project Owner can approve or request changes (`orch approve`,
`orch changes`, dashboard Human Review, GitHub `/approve` `/changes`), hold a merge (`/hold`), stop or retry a
task, add notes (injected as highest-priority instructions), set directives (added to every system prompt) and
answer agent questions. `[human] review_level`, `merge_approval` and `milestone_signoff` decide where work
waits. Every action is an audited event.

## Memory, skills, org design

- **Memory**: each gate rejection becomes a lesson for the owning department; agent `learnings` and human facts
  are stored too. The top matches for a task are added to its prompt; mirrored to `departments/<id>/LESSONS.md`
  and `shared/knowledge-base/MEMORY.md`.
- **Skills**: `.ai-org/config/skills/<name>/SKILL.md`, assigned per department/agent or globally. Agents get a short
  index and Read the full file on demand (SKILLS.md).
- **Org design**: after discovery the Org Designer may tailor departments and specialists
  (`[org] design_after_discovery`, `auto_apply`); leads may hire specialists at runtime (`max_hires_per_department`).

## GitHub sync (`gitops/sync.py`)

The orchestrator acts on the agents' behalf through an authenticated `gh` and signs posts with the agent's name.
PR per task (`dept/<dept>/<task>` -> `integration`), gate decisions as PR comments, issues for defects /
cross-department requests / agent questions, owner comment commands (polled every `[github] poll_sec`), and
intake of issues you open with label `orch` (+ `dept:<id>`). `GitHubSync.release` (tag + GitHub Release) exists
and is called when a release approval is granted. Everything is a no-op without a GitHub remote or with
`[github] sync = false`.

## Where to extend

| You want | Change |
|---|---|
| a department or specialist | `.ai-org/config/departments.toml` in the org repo (no engine change) |
| gates, risk rules, budgets, routing, test commands | `.ai-org/config/policy.toml` |
| a skill | `.ai-org/config/skills/<name>/SKILL.md` + `skills = [...]` (SKILLS.md) |
| a model backend | implement `Provider.run` in `providers/` and register it in `get_provider` (PROVIDERS.md) |
| a new gate | `gate_<name>` method in `workflow/gates.py`, then list it in `[gates]` |
| a notification channel | `human/notify.py` |
| prompts | `agents/prompts.py` (ORG_RULES is sent on every call: keep it short) |
