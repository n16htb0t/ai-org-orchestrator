# Providers

A provider runs one agent call inside a working directory and returns structured output. The engine never talks
to a model directly; everything goes through `orchestrator/providers/base.py`.

## Interface

```python
class Provider(ABC):
    name = "base"
    @abstractmethod
    def run(self, call: AgentCall) -> AgentResult: ...
```

`AgentCall` (input):

| Field | Meaning |
|---|---|
| `agent_id`, `department`, `purpose`, `task_id` | who is running and why (`work`, `decompose`, `gate_qa`, ...) |
| `system_prompt`, `prompt` | ORG_RULES + role + directives + skills index; task prompt with context, notes, memory |
| `cwd` | the task worktree |
| `model`, `fallback_model` | from the router (tier -> model name for this provider) |
| `schema` | JSON schema the final output must match |
| `tools`, `bash_allow` | department tool allowlist and Bash command prefixes |
| `budget_usd`, `timeout_sec` | hard per-call caps |
| `sandbox_rw` | when set, run confined (bubblewrap) with only these paths writable |
| `log_path` | live JSONL transcript for the dashboard |
| `on_start(pid)` | lets humans stop a running agent |

`AgentResult` (output): `ok`, `output` (dict matching the schema), `text`, `model`, token counts
(`input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`), `cost_usd`, `duration_sec`,
`error`, `error_class` (`transient` | `invalid_output` | `timeout` | `budget` | `fatal` | `quota`).

What the engine does with `error_class`: `transient` -> retry with exponential backoff
(`[execution] transient_retries`); `quota` -> pause the org until the reset time (or `quota_pause_min`) without
charging the task an attempt; others -> the task is rejected or fails after `max_attempts`.

## Built-in providers

| Name | What it does |
|---|---|
| `claude-cli` (reference) | headless Claude Code (`claude -p`) in the worktree: no user settings/plugins/MCP, tool and Bash allowlists, `--max-budget-usd`, `--json-schema`, `--fallback-model`, timeout, live transcript, bubblewrap sandbox, kills the process tree on stop/timeout, detects plan usage limits as `quota`. No API key needed when Claude Code is logged in. |
| `anthropic-api` | Messages API over `urllib` (needs `ANTHROPIC_API_KEY`); returns structured JSON, does not edit files. Use for non-editing calls. |
| `mock` | deterministic fake for tests |

Selected today by `[routing] provider`, with model names per tier in `[routing.tiers.<provider>]`.

## Writing a provider

1. Subclass `Provider`, implement `run(call)`. Respect `cwd`, `tools`, `bash_allow`, `budget_usd`,
   `timeout_sec`, and `sandbox_rw` (or document that you cannot).
2. Return output that matches `call.schema`; on failure set `ok=False` and the right `error_class`.
3. Register it in `get_provider()` and add `[routing.tiers.<name>]` to `policy.toml`.
4. Test with the gate/engine tests in `tests/` using your provider in place of `mock`.

## Multi-provider configuration (in progress)

Another change is adding named providers, failover and per-department routing. The intended shape is below;
**see `orchestrator/config/policy.toml` for the authoritative keys** once it lands.

```toml
[providers.claude]
type = "claude-cli"                       # claude-cli | openai-compat | agent-cli
tiers = { cheap = "haiku", standard = "sonnet", strong = "opus" }

[providers.local]
type = "openai-compat"                    # any OpenAI-compatible endpoint (vLLM, Ollama, LM Studio, gateways)
base_url = "http://127.0.0.1:11434/v1"
api_key_env = "LOCAL_API_KEY"
tiers = { cheap = "qwen-small", standard = "qwen-medium", strong = "qwen-large" }

[providers.codex]
type = "agent-cli"                        # another coding-agent CLI driven headlessly in the worktree
tiers = { standard = "...", strong = "..." }

[routing]
provider = "claude"                       # default provider
failover = ["local"]                      # tried in order on quota / transient provider failure
department_provider = { qa = "codex", documentation = "local" }
```

Notes:
- `openai-compat` is a chat/completions backend: it cannot edit files itself, so file-editing work needs an
  agent runtime (`claude-cli` or `agent-cli`).
- The isolation layers that do not depend on the provider (worktree, write-scope check on the diff, gates,
  budgets) apply to every provider. The OS sandbox applies when the provider launches a local process.
