# providers
How agents run. `base.py` defines AgentCall → AgentResult and the provider pool.
- `claude_cli.py`: headless Claude Code in a bubblewrap sandbox (reference provider).
- `openai_compat.py` + `tools.py`: agent loop over any OpenAI-compatible API with confined file/bash tools.
- `agent_cli.py`: Codex / Gemini / OpenCode / Aider CLIs.
- `anthropic_api.py`: text-only Messages API; `mock.py`: scripted provider for tests.
