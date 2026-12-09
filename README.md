<div align="center">

# 🏢 Headless Inc.

### Hand it a `PLAN.md`. Get a whole AI software company that builds it, and you're the boss.

Designs its own team · up to 19 departments · ~190 named AI agents · real quality gates · **you hold the final say**

![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![License](https://img.shields.io/badge/license-MIT-green)
![Dependencies](https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-brightgreen)
![Claude Code](https://img.shields.io/badge/runs%20on-Claude%20Code-d97757)
![MCP](https://img.shields.io/badge/MCP-19%20tools-purple)
![Skills](https://img.shields.io/badge/skills-10%20built--in%20%2B%20your%20own-orange)
![Stars](https://img.shields.io/github/stars/n16htb0t/headless-inc?style=social)

[What happens](#-what-actually-happens-when-you-run-it) · [Quickstart](#-quickstart) · [Why this one](#-why-headless-inc) ·
[Features](#-what-you-get) · [Skills](#-skills-built-in-and-your-own) · [Questions](#-questions-people-ask)

</div>

<p align="center">
  <img src="docs/images/dashboard-org-chart.png" alt="Headless Inc. dashboard: org chart with 189 agents in 19 departments, you at the top" width="900">
  <br><sub>The dashboard's org chart: you at the top, then the orchestrator, the Project Manager and the department leads (here the full bench of 19).</sub>
</p>

---

## 🤔 What is this, in 30 seconds?

- **You write** a `PLAN.md`: what you want built, in plain words.
- **It designs its own team** for that plan: it picks the departments and specialists the project needs from a
  bench of 19 departments (product, architecture, backend, frontend, QA, security, DevOps and more), each agent with
  a name and a job.
- **They build it** in parallel, check each other's work and open real pull requests on a real GitHub repo (with `--github`).
- **You decide.** Nothing important ships without your OK, and you can stop, redirect or overrule anyone.

Most AI coding tools give you **one agent** and hope for the best. Headless Inc. gives you an **organization**,
with the rules a real one has: agents can only touch their own team's code, the reviewer can't edit what they
review, nobody approves their own work, and nothing counts as done until it is verified.

> **No API key needed.** Agents run as headless Claude Code sessions (that's the "Headless").
> **No dependencies.** Pure Python standard library.

## 🎬 What actually happens when you run it

Say your plan is *"a team task tracker with an API, a web UI, logins and a weekly digest email"*:

1. **The Chief Product Officer reads your plan** and writes a proper spec with numbered requirements.
   You approve the vision (or pass `--yes` to skip ahead).
2. **The Org Designer builds the team** for *this* project. No web UI in the plan? Frontend and UI/UX are switched
   off. Need a payments expert? A specialist is hired. It also suggests skills. Product, Project Management, QA,
   Review and Security can never be cut. The new org chart waits for your OK, then it's applied.
3. **The Project Manager breaks it into milestones and tasks**, each with an owner, dependencies, acceptance criteria
   and the files it will touch.
4. **Teams build in parallel.** *Rosa · Backend Architect* writes the API on its own branch while the frontend team
   builds the UI on theirs. Tasks that touch the same files never run at the same time.
5. **Every change goes through gates:** tests, QA, an independent reviewer, security for risky work. Rejected work
   goes back to its owner with the feedback, not into your lap.
6. **Questions reach you only when they're really yours.** A department lead answers the technical ones first. You get
   the owner decisions, with context, 2–4 options and a recommendation.
7. **You sign off the milestone.** Then approve the release: it merges to `main`, tags and publishes a GitHub Release.

All the while, the dashboard shows who is working on what, live transcripts, costs, and an inbox of everything
waiting on you.

## 📄 What a PLAN.md looks like

Plain markdown: what you want, the rules, and the milestones. This one ships with the repo as a benchmark
(`orchestrator/evals/suites/wordfreq/PLAN.md`):

```markdown
# WordFreq — Plan

A tiny command-line tool and library that reports the most frequent words in text.

## Requirements
- Python 3.11+, standard library only. Package at `app/wordfreq/` with a CLI
  `python -m wordfreq [--top N] [--ignore-case] [--stopwords FILE] [FILE ...]` (stdin when no FILE).
- `top_words(counts, n)`: highest count first, ties alphabetical.
- CLI prints one `word<TAB>count` per line; exit code 2 with a clear message on a missing file.
- Tests with pytest under `app/wordfreq/tests/`.

## Milestones
1. M1 Core library + CLI + tests.
```

From that, the org writes an official spec with numbered requirements, plans tasks with owners, dependencies and
acceptance criteria, builds them, gates them, and asks you to sign off the milestone.

## ⚡ Quickstart

**You need:** Python 3.11+, `git`, and Claude Code logged in. Optional: `gh` logged in (GitHub sync) and
`bwrap` (OS sandbox, Linux only).

```bash
git clone https://github.com/n16htb0t/headless-inc.git && cd headless-inc

python3 -m orchestrator build path/to/PLAN.md --dest ../MyProject --name "My Project" --github --yes
python3 -m orchestrator -C ../MyProject dashboard     # open http://127.0.0.1:8765, start at "Needs you"
```

| Flag | Meaning |
|---|---|
| `--dest` / `--name` | where to create the project and what to call it |
| `--github` | create a private GitHub repo, push and protect branches (`--public` for a public one) |
| `--yes` | pre-approve the vision gate; without it, discovery waits for your OK |
| `--milestones M1,M2` | build only these milestones |

Stopped or crashed? Run the same command again: state survives and it picks up where it left off.

Want a short command? `uv tool install -e .` gives you `orch` (the same as `python3 -m orchestrator`).

### 🤖 Or run your company from inside Claude Code

```bash
orch -C ../MyProject claude-setup    # writes .mcp.json and a /orch command into the project
cd ../MyProject && claude            # approve the "orch" MCP server, then type /orch
```

Then just talk to it: *"what's waiting on me?"*, *"approve the backend task"*, *"tell the frontend team to use
Tailwind"*, *"pause everything"*. 19 MCP tools cover status, tasks, inbox, approvals, answers, notes, directives,
pause/resume, stop/retry, unblock, override, adding tasks, scouting and memory.

## 🧭 How it works

```mermaid
flowchart LR
    P[📄 PLAN.md] --> S[Spec<br/>numbered requirements]
    S --> O[Org Designer<br/>picks the team]
    O --> M[Milestone plans<br/>owners · deps · acceptance criteria]
    M --> B[Parallel build<br/>worktree + branch per task]
    B --> G{Quality gates<br/>tests · CI · QA · review · security}
    G -- rejected, with feedback --> B
    G -- passed --> I[Integration + merge]
    I --> Y[👤 Your milestone sign-off]
    Y --> R[🚀 Tag + GitHub Release]
```

**The org chart.** Project Management · Product & Business Analysis · Research · Competitive Intelligence ·
Architecture · UI/UX · Backend · Frontend · API · AI/ML Engineering · Data Engineering · Merger & Integration ·
QA · Independent Review · Security & Privacy · DevOps · SRE · Documentation · Maintenance.

Every agent has a name and a role (*"Rosa · Backend Architect"*) and may only write inside its department's
files. That rule is checked on the real git diff, not just asked for in a prompt.

<p align="center">
  <img src="docs/images/dashboard-departments.png" alt="Departments page: each department's lead, agents, work done, rework rate and spend against budget" width="900">
  <br><sub>Departments: every team's lead, headcount, progress, rework rate and spend against its budget.</sub>
</p>

**What your project repo looks like.** The product and the company that builds it are kept apart:

```text
MyProject/
├── app/        # the product only: code, tests, infrastructure, docs
└── .ai-org/    # the company: spec, config, departments, tasks, quality, reviews, vision board
```

## 🆚 Why Headless Inc.?

There are great tools in this space. Here's where this one sits:

| If you use… | You get… | Headless Inc. adds… |
|---|---|---|
| A single coding agent (Codex, OpenHands, SWE-agent) | one agent loop on your repo | a whole team, working in parallel, checking each other's work |
| An agent framework (CrewAI, LangGraph, AutoGen) | building blocks to design your own org | an org that **designs itself** for each project, staffed and governed. Write a plan and go |
| A role-play "AI company" (MetaGPT, ChatDev) | roles that follow a script in a chat | roles **enforced on the real repo**: write scopes on the git diff, gates that can't edit what they judge, no self-approval |
| A fleet runner (parallel agents on worktrees) | many agents, PRs, a review lane | a full SDLC: spec → traceability matrix → risk-tiered gates → defect lifecycle → release |

Full write-up, including where others are ahead: [Competitive analysis](docs/COMPETITIVE_ANALYSIS.md).

## ✨ What you get

| | |
|---|---|
| ✅ **Honest quality** | Risk-based gates: department tests, CI, QA, independent review, security, supervisor or human merge approval. A tamper check between gating and merge. Defect lifecycle (P0–P4) and a requirements traceability matrix. |
| 🔒 **Real isolation** | A git worktree and branch per task. Bubblewrap OS sandbox on Linux (writes only to the task; `~/.ssh` and other secrets hidden). Write scope enforced on the real diff and in CI. |
| 🏎️ **Fast and cheap** | Parallelism sized to your machine (~1 agent per CPU core within RAM). Tasks touching the same files never run together. Risk-tiered models, cost forecasts, optional budgets, pause/auto-resume on usage limits. |
| 🏗️ **Self-organizing** | An Org Designer agent reads your spec and shapes the org for that project: switches off departments you don't need, adds specialists or whole departments you do, suggests skills. Core safety teams can't be removed, and you approve the new org before it applies (or set `[org] auto_apply`). Agents can also request specialists at runtime. |
| 🧠 **It learns** | Team memory (lessons from rejections, agent learnings, your facts), 10 built-in skills plus [your own](#-skills-built-in-and-your-own), per department or per agent. |
| 🐙 **GitHub-native** | One PR per task with gate decisions as comments, issues for defects and questions, issue intake (label `orch`), comment commands, releases. |
| 🔌 **Any model** | Claude Code by default; any OpenAI-compatible API (OpenAI, Ollama, OpenRouter, Groq, Gemini…); Codex, Gemini, OpenCode and Aider CLIs. Provider per department, with failover. |
| 📊 **See everything** | Dashboard with live agents and transcripts, research reports and diffs, task tree / graph / table, org chart, quality, costs and context, memory and skills. |
| 🛰️ **Watches the market** | `orch scout` scans competitors and open source and proposes ideas for your Vision Board. You accept or reject. |
| 🧪 **Benchmarked** | `orch eval` builds reference plans end to end and scores them with hidden tests. |

## 🧩 Skills: built in, and your own

Skills are reusable instruction packs in Claude Code's `SKILL.md` format, given to the departments that need
them. They work with **every provider**, not just Claude.

**10 skills come built in**, and every new project gets its own copy, so you can edit them per project:

| Skill | What it teaches | Who gets it |
|---|---|---|
| `test-driven-development` | write the failing test first | all code departments |
| `systematic-debugging` | find the root cause before fixing | code departments, QA |
| `verification-before-completion` | prove it works with real output before saying "done" | code departments, QA |
| `receiving-code-review` / `requesting-code-review` | handle gate feedback; the reviewer's rubric | code departments / reviewers |
| `writing-plans` | turn goals into concrete plans | Project Management |
| `brainstorming` | explore options before committing | Product |
| `impeccable` | polished, accessible UI design | Frontend, UI/UX |
| `ponytail` / `ponytail-review` | the smallest complete change: less code, fewer tokens | code departments, Maintenance / reviewers, QA |

From [obra/superpowers](https://github.com/obra/superpowers), [pbakaus/impeccable](https://github.com/pbakaus/impeccable)
and [DietrichGebert/ponytail](https://github.com/DietrichGebert/ponytail), adapted to work inside the org.

**Bring your own.** Already have Claude Code skills? Hand them to a whole department in one command:

```bash
orch skill add ~/.claude/skills/fastapi-patterns --department backend
```

Or write one yourself. It's just markdown:

```markdown
---
name: fastapi-patterns
description: Use when adding FastAPI endpoints - routing, dependencies, error responses
---
Your team's rules, patterns and examples go here.
```

Give skills to the **whole org** (`[skills] global`), a **department**, or **one specialist** (e.g. an
"Authentication Engineer" with an `oauth-hardening` skill).

**They don't bloat prompts.** Each agent sees only a one-line index of its skills and opens the full file only when
the task needs it, so an unused skill costs a single line. After discovery, the Org Designer can also suggest skills
for your project; installing them is your call. More: [Skills guide](docs/SKILLS.md).

## ❓ Questions people ask

**Do I need an API key?** No. By default agents run through your logged-in Claude Code. Other providers are optional.

**Is it expensive?** Every task is built once and then checked by several gates, so it uses more calls than a
single agent. In return, you get work that was tested and reviewed. Use cheaper model tiers, optional budgets and
`orch forecast` to keep it in check. On a Claude subscription, cost figures show usage, not billing.

**Does it work on macOS / Windows?** It runs anywhere Python 3.11, git and Claude Code run. The OS sandbox
(bubblewrap) is Linux-only; elsewhere, write limits are enforced on the git diff.

**Can I stop it if it goes off the rails?** Yes: `orch pause`, `orch stop T`, or `/stop` on the PR. A watchdog also
pauses the org on spend spikes and flags slow runs and rework loops.

**What if my machine restarts mid-build?** Run the same command again. State is saved and it resumes.

**Does it always use all 19 departments?** No. The Org Designer keeps only what your project needs (plus the
safety teams that are always on) and can add specialists. You approve the team, and can reshape it later: rerun
the Org Designer with `orch staff`, or edit `departments.toml` yourself.

**Can my team use it?** Yes. Add humans with roles (owner, maintainer, reviewer, observer) and steer from GitHub with
`/approve`, `/changes`, `/hold`, `/stop`, `/retry`, `/answer`, `/note` comments.

**What can I build with it?** Anything you can describe in a plan and that runs from a git repo: APIs, web apps, CLIs,
libraries. Each build creates a fresh repo that the org owns from day one.

## 📖 Reference

<details>
<summary><b>All commands</b></summary>

All commands take `orch -C <project> …`.

| Command | Purpose |
|---|---|
| `build PLAN.md --dest D --name N [--github] [--yes] [--milestones M1,M2]` | full pipeline, milestone by milestone |
| `status [--tasks]` · `review` · `questions` · `forecast [--milestone M]` · `events [--task T]` | see what's happening and what's waiting on you |
| `approve APR [--note]` · `changes APR --note` · `answer APR "…"` · `override T` | decide |
| `note T "…" [--restart]` · `directive add/list/remove` · `memory add/list` | steer |
| `pause` · `resume` · `stop T` · `retry T` · `unblock T` · `cancel T` · `revert T --reason` | control |
| `plan --milestones M2` · `run [--milestone M] [--no-wait]` · `task add/show` · `release` | plan and run |
| `staff` · `skill add PATH --department D` · `skill list/assign` | shape the organization |
| `scout [--now]` · `proposal list/accept/reject` | competitive intelligence → Vision Board |
| `dashboard [--port 8765]` · `mcp` · `claude-setup [--global]` · `github --name N` · `eval` | interfaces |

Global options: `-C <project>` (or `$ORCH_REPO`), `--as <human>` (or `$ORCH_AS`) to act as another configured human.

</details>

<details>
<summary><b>Configuration</b></summary>

Each project keeps its config in its own repo:

- `.ai-org/config/departments.toml`: departments, agents, write scopes, skills, budgets
- `.ai-org/config/policy.toml`: gates, risk rules, human roles, merge approval, providers and routing, budgets,
  sandbox, GitHub, notifications, watchdog

| Want… | Set |
|---|---|
| Cheaper runs | lower model tiers in `[routing.tiers.*]`, `merge_approval = "auto"` |
| Stricter runs | `review_level = "high"`, `merge_approval = "human"` |
| Every merge waits for you | `[human] merge_approval = "human"` |

</details>

## 📚 Docs

- [User guide](docs/USER_GUIDE.md): solo developer and team workflows
- [Architecture](docs/ARCHITECTURE.md): how the engine fits together
- [Providers](docs/PROVIDERS.md): other models and agent CLIs
- [Skills](docs/SKILLS.md): adding and assigning skills
- [User stories with status](docs/USER_STORIES.md)
- [Competitive analysis](docs/COMPETITIVE_ANALYSIS.md)

## ⚠️ Known limits

We'd rather tell you than have you find out:

- The OS sandbox needs Linux + bubblewrap; elsewhere only diff-based write enforcement applies.
- Providers other than Claude Code are tested against fakes, not yet against live endpoints.
- Branch protection on private repos needs a paid GitHub plan; CI runs only if GitHub Actions can run for the repo.
- The dashboard acts as the Project Owner (per-person dashboard logins aren't built yet; roles apply in CLI and GitHub).
- Cost figures are list-price estimates; on a subscription they measure usage, not billing.

## 🤝 Contributing

Issues and PRs are welcome. Built something with Headless Inc.? Open an issue and show it off.

If you like the idea, a ⭐ helps other people find it.

[![Star History Chart](https://api.star-history.com/svg?repos=n16htb0t/headless-inc&type=Date)](https://star-history.com/#n16htb0t/headless-inc&Date)

## 📜 License

[MIT](LICENSE).

Bundled third-party skills keep their licenses (MIT: obra/superpowers, DietrichGebert/ponytail; Apache-2.0:
pbakaus/impeccable). See `orchestrator/config/skills/THIRD_PARTY_NOTICES.md`.
