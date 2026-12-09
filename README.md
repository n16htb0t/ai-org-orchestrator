<div align="center">

# 🏢 Headless Inc.

### Hand it a `PLAN.md`. Get a whole AI software company that builds it, and you're the boss.

19 departments · ~190 named AI agents · real quality gates · one GitHub repo · **you hold the final say**

![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![License](https://img.shields.io/badge/license-MIT-green)
![Stars](https://img.shields.io/github/stars/n16htb0t/headless-inc?style=social)
![Dependencies](https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-brightgreen)
![Claude Code](https://img.shields.io/badge/runs%20on-Claude%20Code-d97757)
![MCP](https://img.shields.io/badge/MCP-19%20tools-purple)
![Providers](https://img.shields.io/badge/providers-Claude%20%7C%20OpenAI%20%7C%20Ollama%20%7C%20Gemini%20%7C%20Codex-lightgrey)

[Quickstart](#-quickstart) · [How it works](#-how-it-works) · [Features](#-what-you-get) · [Commands](#-commands) · [Docs](#-docs)

</div>

---

Most AI coding tools give you **one agent** and hope for the best. **Headless Inc.** gives you an **organization**:
product managers write the spec, architects plan milestones, backend and frontend teams build in parallel, QA,
reviewers and security gate every change, and nothing counts as done until it is verified.

You are the **Project Owner**, the top authority over the whole org. Approve, reject, redirect, pause or
override anything, from a dashboard, the CLI, GitHub comments or right inside Claude Code.

```text
PLAN.md ──► spec ──► org design ──► milestones ──► parallel build ──► gates ──► merge ──► your sign-off ──► release
```

> No API key needed: agents run as headless Claude Code sessions. Pure Python standard library, nothing to `pip install`.

## ⚡ Quickstart

```bash
git clone https://github.com/n16htb0t/headless-inc.git && cd headless-inc
# needs Python >= 3.11 and a logged-in Claude Code

python3 -m orchestrator build path/to/PLAN.md --dest ../MyProject --name "My Project" --github --yes
python3 -m orchestrator -C ../MyProject dashboard     # open http://127.0.0.1:8765, start at "Needs you"
```

Want a short command? `uv tool install -e .` gives you `orch` (the same as `python3 -m orchestrator`).

### 🤖 Or run your company from inside Claude Code

```bash
orch -C ../MyProject claude-setup    # writes .mcp.json and a /orch command into the project
cd ../MyProject && claude            # approve the "orch" MCP server, then type /orch
```

19 MCP tools: status, tasks, inbox, approve, request changes, answer, note, directive, pause/resume, stop/retry,
unblock, override, add task, scout, memory, run in background.

## 🧭 How it works

```mermaid
flowchart LR
    P[📄 PLAN.md] --> S[Spec<br/>PROJECT_*.md]
    S --> O[Org design<br/>19 departments]
    O --> M[Milestone plans<br/>owners · deps · acceptance criteria]
    M --> B[Parallel build<br/>worktree + branch per task]
    B --> G{Quality gates<br/>tests · CI · QA · review · security}
    G -- rejected --> B
    G -- passed --> I[Integration + merge]
    I --> Y[👤 Your milestone sign-off]
    Y --> R[🚀 Tag + GitHub Release]
```

**The org chart.** Project Management · Product & Business Analysis · Research · Competitive Intelligence ·
Architecture · UI/UX · Backend · Frontend · API · AI/ML Engineering · Data Engineering · Merger & Integration ·
QA · Independent Review · Security & Privacy · DevOps · SRE · Documentation · Maintenance.
Each agent has a name and a role ("Rosa · Backend Architect") and may only write inside its department's scope.

## ✨ What you get

| | |
|---|---|
| 👑 **You stay in charge** | A "Needs you" inbox; approve or request changes; agents ask you questions; notes on tasks and org-wide directives; pause, stop, retry, cancel, override any gate, revert a merged task. Several humans with roles: owner, maintainer, reviewer, observer. |
| ✅ **Honest quality** | Risk-based gates: department tests, CI, QA, independent review, security, supervisor or human merge approval. A tamper check between gating and merge. Defect lifecycle (P0–P4) and a requirements traceability matrix. |
| 🔒 **Real isolation** | A git worktree and branch per task. Bubblewrap OS sandbox on Linux (writes only to the task, `~/.ssh` and other secrets hidden). Write scope enforced on the real diff and in CI. Gate agents can't change the code they judge or gate their own work. |
| 🏎️ **Fast and cheap** | Parallelism sized to your machine (~1 agent per CPU core within RAM). Path-aware scheduling, so tasks touching the same files never run together. Risk-tiered models, cost forecasts, optional budgets, and pause/auto-resume on provider usage limits. |
| 🧠 **It learns** | Team memory (lessons from rejections, agent learnings, your facts), skills per department (TDD, debugging, verification, UI design, lean code) and specialists hired at runtime. |
| 🐙 **GitHub-native** | One PR per task with gate decisions as comments, issues for defects and questions, issue intake (label `orch`), comment commands `/approve /changes /hold /stop /retry /answer /note`, and releases. |
| 🔌 **Any model** | Claude Code by default; any OpenAI-compatible API (OpenAI, Ollama, OpenRouter, Groq, Gemini…); Codex, Gemini, OpenCode and Aider CLIs. Provider per department, with failover. |
| 📊 **See everything** | Dashboard with live agents and transcripts, a showcase of research reports and diffs, task tree / graph / table, org chart, quality, costs and context, memory and skills. |
| 🧪 **Benchmarked** | `orch eval` builds reference plans end to end and scores them with hidden tests. |

## 🛠 Commands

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

## ⚙️ Configuration

Each project keeps its config in its own repo:

- `.ai-org/config/departments.toml`: departments, agents, write scopes, skills, budgets
- `.ai-org/config/policy.toml`: gates, risk rules, human roles, merge approval, providers and routing, budgets,
  sandbox, GitHub, notifications, watchdog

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

Issues and PRs are welcome. If Headless Inc. built something for you, open an issue and show it off.
If you like the idea, a ⭐ helps other people find it.

## 📜 License

[MIT](LICENSE).

Bundled third-party skills keep their licenses (MIT: obra/superpowers, DietrichGebert/ponytail; Apache-2.0:
pbakaus/impeccable). See `orchestrator/config/skills/THIRD_PARTY_NOTICES.md`.
