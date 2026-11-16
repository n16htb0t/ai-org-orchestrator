# User stories — status check (2026-11-16)

Legend: **Done** = implemented and covered by a test or a verified live run · **Partial** = works with limits
(stated) · **Missing** = not built. Evidence points at tests (`tests/…`), commands, or the live SignalWatch build.

## Persona 1 — Solo developer (Project Owner)

| # | As a solo developer I want… | Status | Evidence / limits |
|---|---|---|---|
| S1 | to hand over a PLAN.md and get a governed repo, spec and GitHub repo in one command | Done | `orch build PLAN.md --dest D --name N --github --yes`; live: SignalWatch |
| S2 | the system to turn my plan into a vision, numbered requirements, roadmap and risks before coding | Done | discovery task; `tests/test_engine.py::test_discovery_then_plan`; SignalWatch PROJECT_*.md |
| S3 | an org staffed for *this* project (only needed departments, project specialists) | Done | `orch staff`, Org Designer + `apply`, runtime hiring; `tests/test_human_loop.py::test_org_design_*`, `test_lead_can_hire_*` |
| S4 | work to run in parallel and fast without agents clobbering each other | Done | worktree per task, path-aware scheduling, in-place conflict resolution; `test_merge_conflict_resolved_in_place_*` |
| S5 | to see what every agent is doing right now | Done | dashboard Live view (streamed transcripts), `/api/runs`, Agent Logs |
| S6 | agents to ask me when a decision is mine, and wait only if they must | Done | `questions` (blocking/FYI) → Inbox, GitHub issue, `orch answer`; `test_blocking_question_*` |
| S7 | to steer a task or the whole org in plain words | Done | `orch note T "…" [--restart]`, `orch directive add`, GitHub `/note`; `test_notes_and_directives_reach_agents` |
| S8 | to stop, pause, retry or cancel anything instantly | Done | `orch stop/pause/resume/retry/cancel`, MCP tools, dashboard; `test_human_stop_*` |
| S9 | the final say over any gate | Done | `orch override T`, owner-only; `test_merge_approval_human_and_override` |
| S10 | to review only what matters (not every change) | Done | `review_level`, `merge_approval` (auto/supervisor/human), milestone sign-off |
| S11 | agents never to touch files outside their job | Done | real-diff enforcement + CI check; `test_department_isolation`, `test_write_outside_workspace_*`, `test_ci_ownership_script` |
| S12 | agents never to read my SSH keys or tokens | Done | sandbox hides ~/.ssh, ~/.aws, ~/.config/gh… (`[sandbox] hide`); `test_sandbox_hides_secret_dirs` (Linux + bwrap only) |
| S13 | not to waste my plan's usage limit or money | Done | budgets with reservations, risk-tiered models, combined QA+review, quota pause; `test_quota_limit_*`, `test_parallel_calls_cannot_overshoot_*` |
| S14 | honest status: nothing marked done unless verified | Done | gates + tamper check, honest defect closing; `test_integration_refuses_ungated_*`, `test_defects_from_passing_attempt_*` |
| S15 | it to survive crashes, reboots and provider limits without losing work | Done | recovery, gate resume, orphan kill; `test_recovery_after_restart`, `test_restart_during_gates_*` |
| S16 | to drive everything from Claude Code | Done | `orch claude-setup` + MCP server (19 tools) + `/orch`; `tests/test_mcp_cli.py` |
| S17 | to use other models / agents (OpenAI, Ollama, Codex…) | Partial | providers + failover built and tested against fakes; no real non-Claude endpoint verified yet |
| S18 | agents to remember lessons and my preferences | Done | team memory (gate lessons, agent learnings, owner facts) injected per task; `test_memory_learns_*` |
| S19 | to add my own skills | Done | `orch skill add PATH --department D`, bundled Superpowers/Impeccable/Ponytail; `tests/test_skills_bundle.py` |
| S20 | to see research and market findings, and code diffs, in one place | Partial | Showcase view in progress (UI redesign); reports already in repo (`shared/knowledge-base/competitors/*`) |
| S21 | a phone notification when I'm needed | Partial | `[notify]` ntfy/Discord/Slack webhook — not configured by default; no native mobile app |
| S22 | to start a new project from the dashboard | Missing | CLI / MCP only |
| S23 | a cost estimate before a milestone runs | Done | `orch forecast [--milestone M]` from this project's own cost history; `test_revert_merged_task_and_forecast` |
| S24 | to undo a merged task | Done | `orch revert T --reason …` reverts the merge on integration and reopens the task with the reason; `test_revert_merged_task_and_forecast` |
| S25 | to change requirements mid-project and have the plan adapt | Partial | add tasks (`orch task add`, GitHub issues labelled `orch`), milestone "request changes" re-plans; no full re-plan from an edited PLAN.md |

## Persona 2 — Company / team lead

| # | As a team lead I want… | Status | Evidence / limits |
|---|---|---|---|
| C1 | one repo as the source of truth with PRs, issues and releases | Done | GitHub sync: PR per task, issues for defects/questions/requests, tag + Release on approval |
| C2 | several humans with different powers | Done | `[[humans]]` roles owner/maintainer/reviewer/observer + `approver:<kind>`, `--as`; `test_humans_roles_and_permissions` |
| C3 | reviewers to act from GitHub without the CLI | Done | comment commands `/approve /changes /hold /stop /answer /note`, per role; `test_github_owner_commands` |
| C4 | CI to be part of the gate | Partial | `ci` gate waits for GitHub checks and feeds failures back; the live GitHub path is not yet exercised in a test |
| C5 | a full audit trail of who decided what | Done | append-only `events`, `approvals.decided_by`, gate records with commit SHAs |
| C6 | per-department budgets and cost reports | Done | `budget_usd`, dashboard Cost & context, HISTORY.md per department |
| C7 | branch protection on GitHub | Partial | applied when the plan allows; private repos on free GitHub refuse it (reported, not hidden) |
| C8 | per-person dashboard logins | Missing | dashboard acts as the owner; per-person identity exists in CLI/GitHub only |
| C9 | to measure whether the AI org is getting better | Done | `orch eval` with hidden tests → `evals/results.jsonl`; `tests/test_eval.py` |
| C10 | to pick the better of two attempts on critical work | Done | `best_of_n_risks`; `test_best_of_n_judge_can_pick_alternative` |
| C11 | compliance-friendly records (traceability, defects, reviews) | Done | `quality/traceability.md`, `quality/defects/DEFECTS.md`, `reviews/`, department BOARD/HISTORY |
| C12 | SSO / org-wide policy management | Missing | per-repo `.ai-org/config/policy.toml` only |

## Persona 3 — Reviewer / maintainer (team member)

| # | As a reviewer I want… | Status | Evidence / limits |
|---|---|---|---|
| R1 | an inbox of only what needs me, with context to decide | Done | `orch review`, dashboard Inbox (owner, summary, gate results, changed files) |
| R2 | to request changes with a note that reaches the agent | Done | `orch changes ID --note`, `/changes`; `test_human_review_level_routes_tasks_*` |
| R3 | to hold a merge without blocking everything | Done | `/hold` / `/unhold`; hold blocks only that task |
| R4 | to be told clearly when I lack the role | Done | role message on GitHub, CLI exit code 3 |

## Persona 4 — Observer / stakeholder

| # | As a stakeholder I want… | Status | Evidence / limits |
|---|---|---|---|
| O1 | to see progress without the ability to change anything | Partial | GitHub repo (`tasks/STATUS.md`, PRs) + observer role; the dashboard has no read-only login |
| O2 | release notes I can read | Done | generated GitHub Release notes by department + known issues |

## Gaps to close next
1. S20 Showcase view — in progress (UI redesign).
2. S22 / C8 / O1 dashboard identities: per-person tokens, read-only observer mode, "new project" form.
3. S17 one real non-Claude provider run (Ollama locally is free).
4. S21 notification setup offered by `orch init`.
