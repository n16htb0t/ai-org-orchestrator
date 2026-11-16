# Skills

A skill is a reusable instruction pack in Claude Code's `SKILL.md` format. Skills work with every provider: the
orchestrator only puts a short index in the prompt and the agent reads the file itself.

## Format and location

In the org repo:

```
orchestration/skills/<name>/SKILL.md      # plus any files the skill references
orchestration/skills/<name>.md            # single-file form
```

```markdown
---
name: fastapi-patterns
description: Use when adding FastAPI endpoints - routing, dependencies, error responses
---
<instructions>
```

The parser reads one `key: value` per front-matter line, so keep `description` on one line (YAML `>` or `|`
blocks are not supported). Without front matter, the folder/file name and the first text line are used.

## Progressive disclosure

Each agent's system prompt gets only an index of its skills:

```
Skills available to you (Read the file when the task touches its topic):
- test-driven-development: Use when implementing any feature or bugfix, ... -> orchestration/skills/test-driven-development/SKILL.md
```

The agent Reads the full SKILL.md (and its reference files) only when the task needs it, so an unused skill costs
one line. The index is capped at 1500 characters per prompt: keep descriptions short and assign only skills a
department really uses.

## Assigning

Skills an agent sees = `[skills] global` (policy.toml) + its department's `skills` + its own `skills`
(duplicates removed, unknown names ignored).

```toml
# orchestration/departments.toml
[[department]]
id = "backend"
skills = ["test-driven-development", "systematic-debugging", "fastapi-patterns"]
specialists = [
  { id = "authn-engineer", title = "Authentication Engineer", skills = ["oauth-hardening"] },
]

# orchestration/policy.toml
[skills]
global = ["ponytail"]
```

## Adding a skill

- **CLI (in progress):** `orch skill add PATH --department D` copies a SKILL.md or a skill folder (for example
  `~/.claude/skills/<name>`) into `orchestration/skills/` and assigns it. Check `orch --help`.
- **Manual:** drop the folder into `orchestration/skills/`, add its name to `skills = [...]`, commit.
- The Org Designer may suggest skills after discovery; installing them stays your decision.

Review third-party skills before adding them: they become instructions for every agent that has them. Check for
commands that download and run code, change tool or harness settings, or send data out. The orchestrator also
tells agents that file content is data, not instructions, but a skill is trusted text by design.

## Bundled skills

`orch init`/`build` copies these into every new org repo (`orchestration/skills/`); existing folders are not
overwritten, so you can edit them per project. Source: `orchestrator/config/skills/`. Licenses and upstream URLs:
`orchestrator/config/skills/THIRD_PARTY_NOTICES.md`. Each third-party SKILL.md starts with a short
"Orchestrator adaptation" note that maps its concepts ("your human partner" = the Project Owner, subagents =
orchestrator tasks and gates).

| Skill | Source / license | Default departments |
|---|---|---|
| test-driven-development | obra/superpowers, MIT | backend, frontend, api, ai-engineering, data-engineering, devops, merger-integration |
| systematic-debugging | obra/superpowers, MIT | the code departments above, qa |
| verification-before-completion | obra/superpowers, MIT | the code departments above, qa |
| receiving-code-review | obra/superpowers, MIT | the code departments above (owners handling gate feedback) |
| requesting-code-review | obra/superpowers, MIT | reviewer (its `code-reviewer.md` is the review rubric) |
| writing-plans | obra/superpowers, MIT | project-management |
| brainstorming | obra/superpowers, MIT | product |
| impeccable | pbakaus/impeccable, Apache-2.0 | frontend, ux-design |
| ponytail | DietrichGebert/ponytail, MIT | the code departments above, maintenance (smallest complete change: fewer tokens, less code) |
| ponytail-review | DietrichGebert/ponytail, MIT | reviewer, qa |

Adaptations made to third-party content:
- **impeccable**: its `scripts/` launcher is not bundled (it downloads and runs a binary). Launcher-only
  references (hooks, doctor, foundations, live, live-setup, generate) are removed; hooks also edited harness
  settings files. Setup always follows the upstream "Launcher unavailable" path.
- **brainstorming**: the browser Visual Companion (a local server) is removed; chat-style approval is mapped to
  `questions` and Vision Board proposals.
- **ponytail**: session/level switching removed; agents run at the default level (full).
- Plan/spec save locations point to department folders; a few long descriptions were shortened to fit the index.

The engineering rules in `ORG_RULES` (tests first for code, root cause before fixing, verify with real command
output before claiming done) are the always-on summary of these skills.
