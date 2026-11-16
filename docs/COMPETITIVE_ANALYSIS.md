# Competitive analysis — orchestrator (2026-11-16)

Method: GitHub search (`gh search repos`, `gh repo view` for stars/license/last push), project READMEs, and web
comparisons. Star counts are from the GitHub API on 2026-11-16; feature claims are from each project's own README
unless noted (vendor claims, not independently tested).

## Landscape

| Project | Type | Stars | License | What it is |
|---|---|---|---|---|
| openai/codex | single coding agent (CLI) | 135k | Apache-2.0 | terminal coding agent |
| stablyai/orca | fleet runner | 126k | MIT | run many coding agents (Claude Code, Codex) on worktrees, compare diffs, merge best; SSH worktrees |
| OpenHands/OpenHands | autonomous engineer platform | 94k | MIT | agent servers, Docker sandbox per conversation, any LLM, runs 3rd-party agents, Slack/GitHub/Linear automations, SDK/REST |
| ruvnet/ruflo (ex claude-flow) | swarm harness for Claude Code/Codex | 82k | MIT | MCP server, vector memory, swarm topologies, 5 providers with failover, cost tracker, hooks |
| FoundationAgents/MetaGPT | role-play "software company" | 71k | MIT | PM/architect/engineer/QA SOP; best for greenfield, weak on large existing codebases |
| microsoft/autogen | agent framework | 62k | CC-BY-4.0 | build-your-own multi-agent |
| crewAIInc/crewAI | agent framework | 61k | MIT | role-based crews, build-your-own |
| langchain-ai/langgraph | agent framework | 45k | MIT | stateful graphs, durable execution |
| OpenBMB/ChatDev | role-play software company | 35k | Apache-2.0 | CEO/CTO/programmer chat pipeline |
| Pythagora-io/gpt-pilot | AI developer | 34k | other | step-by-step app builder with human review |
| SWE-agent/SWE-agent | issue-fixing agent | 21k | MIT | GitHub issue → fix; research/benchmarks |
| ParadevAI/Paradev | fleet runner | 16k | MIT | open Codex-App/Conductor alternative |
| OrchestratorInc/agent-orchestrator | fleet runner | 15k | Apache-2.0 | task → merged PR; CI failures + PR comments routed back to owning worker; "Needs you" lane; mobile push; 35+ agents |

Four clusters: (1) frameworks (CrewAI, LangGraph, AutoGen) — you build the org yourself; (2) role-play SDLC
generators (MetaGPT, ChatDev) — SOPs in memory, little real-repo governance; (3) fleet runners (Orca, Agent
Orchestrator, Paradev) — parallel worktrees, PR/CI loop, strong human UX; (4) single autonomous engineers (OpenHands,
SWE-agent, Codex, Devin) — one agent loop, sandboxes, benchmarks.

## Where we are ahead

- **Enforced governance on the real repo**: department write scopes checked on the actual git diff, reverted on
  violation, re-checked in CI; gate agents cannot touch the implementation; no self-approval. None of the clusters
  above enforce ownership like this — role-play frameworks rely on prompts.
- **Risk-tiered independent gates** (tests → QA → review → security → human) with tamper detection between gating
  and merge.
- **Full SDLC artefacts**: PLAN.md → official spec, numbered requirements, traceability matrix, defect lifecycle
  (P0–P4) with honest closing, release gate.
- **Cost governance**: per-department budgets with in-flight reservation, risk-tiered model routing.
- **Human Main Reviewer** with milestone sign-off and change requests that re-plan.

## Gaps, ranked by value / effort

| # | Gap | Who has it | Our state | Proposed fix |
|---|---|---|---|---|
| 1 | CI + PR feedback loop | Agent Orchestrator | local gates only; CI results ignored; no PRs | PR per task; poll check runs; failed CI and PR comments go back to the owning agent as feedback (in progress) |
| 2 | Agents ask the human; "Needs you" lane; notifications | Agent Orchestrator, OpenHands (Slack) | approvals only; agents can't ask | `questions` in agent output, blocking/FYI; push via ntfy/Discord/Telegram/Slack webhook (in progress) |
| 3 | Human controls: pause, stop running agent, message an agent | Agent Orchestrator, Orca | none | pause/resume, stop (kill), retry/cancel, PR comment commands (in progress) |
| 4 | Many providers / agent CLIs + failover | AO (35+ agents), OpenHands (any LLM), Ruflo (5 + failover) | claude-cli only (anthropic-api text-only) | adapters: Codex CLI, Gemini CLI, OpenCode, Aider; OpenAI-compatible tool loop (OpenAI/Ollama/OpenRouter/Groq); per-department provider routing + failover |
| 5 | Cross-task memory / learning | Ruflo (vector memory, learned patterns) | per-task context only | department LESSONS.md distilled from rejections and review findings, injected into prompts; embeddings later |
| 6 | Issue-tracker intake/output | SWE-agent (GitHub issues), OpenHands (Linear/Slack) | PLAN.md + CLI only | GitHub Issues sync: labelled issues → tasks; defects/questions → issues |
| 7 | Container sandbox with services | OpenHands (Docker per conversation) | bwrap, no containers; Docker checks run outside agents | optional Docker runtime per task so agents run compose/integration tests themselves |
| 8 | Browser for UI work/QA | Agent Orchestrator (browser per worker) | QA can't drive UIs | Playwright in the sandbox for frontend + QA departments |
| 9 | MCP | Ruflo (MCP server, 400+ tools) | MCP disabled for agents; none exposed | expose orch as MCP server (status/approve/add task); allowlisted MCP tools per department |
| 10 | Best-of-N / compare diffs | Orca | one attempt at a time | for high-risk tasks run 2 agents, reviewer picks |
| 11 | Self-evaluation / benchmarks | SWE-agent, OpenHands | none for the org itself | eval suite: small reference PLANs + hidden tests; track pass rate, cost, rework per engine release |
| 12 | Distribution | AO desktop app, Ruflo `npx` | `python -m` from source | pip package + `orch` entrypoint, docs site, quickstart |
| 13 | Remote/cloud workers | OpenHands, AO cloud, Orca SSH | single machine | later |

## Where we can be better (internal)

- Cost per task is high (work + 3–4 gate calls; opus for strong review). Measure value per call; skip the QA
  agent when deterministic tests fully cover acceptance; batch small tasks.
- Planning places tasks in departments that cannot write the target paths (seen live). Validate plan tasks against
  write scopes before accepting them.
- `core/engine.py` is a ~750-line monolith; split into scheduler / executor / integrator.
- No architecture doc or provider guide.

## Sources
- GitHub API via `gh repo view` / `gh search repos` (2026-11-16)
- https://github.com/ComposioHQ/agent-orchestrator (redirects to OrchestratorInc/agent-orchestrator)
- https://github.com/ruvnet/ruflo
- https://github.com/All-Hands-AI/OpenHands
- https://arxiv.org/pdf/2308.00352 (MetaGPT)
- https://www.augmentcode.com/tools/open-source-agent-orchestrators
- https://dev.to/jovan_chan_9500711396d4e6/parallel-ai-coding-agents-in-2026-how-to-orchestrate-multiple-claude-code-and-cursor-agents-3291
- https://toolhalla.ai/blog/devin-vs-openhands-vs-swe-agent-2026
- https://learn.engineering.vips.edu/frameworks/metagpt
