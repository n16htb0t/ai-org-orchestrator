"""Runs agents as headless Claude Code sessions (`claude -p`) confined to a task worktree.

Isolation: cwd = the task's git worktree, user settings/plugins/MCP not loaded, tool allowlist per department,
Bash restricted to an allowlist of command prefixes, hard USD budget and wall-clock timeout per call.
Write-scope enforcement does NOT rely on this: the orchestrator diffs the worktree afterwards."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time

from ..core.models import AgentResult
from .base import AgentCall, Provider


class ClaudeCLIProvider(Provider):
    name = "claude-cli"

    def __init__(self, binary: str | None = None):
        self.binary = binary or shutil.which("claude") or "claude"

    def _tools(self, call: AgentCall) -> list[str]:
        tools = [t for t in call.tools if t != "Bash"]
        if "Bash" in call.tools:
            tools += [f"Bash({c} *)" for c in call.bash_allow] + [f"Bash({c})" for c in call.bash_allow]
        return tools

    def run(self, call: AgentCall) -> AgentResult:
        cmd = [self.binary, "-p", call.prompt,
               "--model", call.model,
               "--output-format", "json",
               "--setting-sources", "project",
               "--strict-mcp-config",
               "--no-session-persistence",
               "--permission-mode", "acceptEdits",
               "--append-system-prompt", call.system_prompt,
               "--json-schema", json.dumps(call.schema),
               "--max-budget-usd", f"{call.budget_usd:.2f}",
               "--allowedTools", *self._tools(call)]
        if call.fallback_model:
            cmd += ["--fallback-model", call.fallback_model]
        env = dict(os.environ)
        env.update({"ECC_GATEGUARD": "off", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "ORCH_AGENT": call.agent_id})
        t0 = time.time()
        try:
            proc = subprocess.run(cmd, cwd=call.cwd, env=env, capture_output=True, text=True,
                                  timeout=call.timeout_sec, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return AgentResult(False, {}, model=call.model, duration_sec=time.time() - t0,
                               error=f"timeout after {call.timeout_sec}s", error_class="timeout")
        except FileNotFoundError:
            return AgentResult(False, {}, model=call.model, error="claude CLI not found", error_class="fatal")
        dur = time.time() - t0
        try:
            data = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}
        except (json.JSONDecodeError, IndexError):
            data = {}
        if not data:
            err = (proc.stderr or proc.stdout or "no output")[-800:]
            transient = any(s in err.lower() for s in ("overloaded", "rate limit", "529", "503", "timeout", "econnreset"))
            return AgentResult(False, {}, model=call.model, duration_sec=dur, error=err,
                               error_class="transient" if transient else "fatal")
        u = data.get("usage", {}) or {}
        models = list((data.get("modelUsage") or {}).keys())
        res = AgentResult(
            ok=not data.get("is_error") and data.get("subtype") == "success",
            output=data.get("structured_output") or {},
            text=str(data.get("result", ""))[-4000:],
            model=models[0] if models else call.model,
            input_tokens=int(u.get("input_tokens", 0)), output_tokens=int(u.get("output_tokens", 0)),
            cache_read_tokens=int(u.get("cache_read_input_tokens", 0)),
            cache_write_tokens=int(u.get("cache_creation_input_tokens", 0)),
            cost_usd=float(data.get("total_cost_usd", 0.0)), duration_sec=dur,
        )
        if not res.ok:
            sub = str(data.get("subtype", ""))
            res.error = f"{sub}: {str(data.get('result', ''))[-600:]}"
            if "budget" in sub:
                res.error_class = "budget"
            elif "max_turns" in sub:
                res.error_class = "invalid_output"
            elif data.get("api_error_status") in (429, 500, 502, 503, 529):
                res.error_class = "transient"
            else:
                res.error_class = "fatal"
        elif not res.output:
            res.ok, res.error, res.error_class = False, "no structured output", "invalid_output"
        return res
