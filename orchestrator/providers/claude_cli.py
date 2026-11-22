"""Runs agents as headless Claude Code sessions (`claude -p`) confined to a task worktree.

Isolation layers:
  1. cwd = the task's git worktree; user settings/plugins/MCP not loaded; per-department tool allowlist;
     Bash limited to an allowlist of command prefixes; hard USD budget and wall-clock timeout per call.
  2. OS sandbox (bubblewrap): the whole agent process tree sees `/` read-only and a private /tmp; only the
     worktree and the tool caches it needs are writable. The state DB, other worktrees and the main repo are
     unreachable for writes even through python/cp/sed.
  3. The orchestrator diffs the worktree afterwards and reverts anything outside the department's scope.
The transcript is streamed to `call.log_path` so the dashboard can show what each agent is doing live."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from ..core.models import AgentResult
from .base import AgentCall, Provider


def bwrap_prefix(cwd: Path, rw: list[str]) -> list[str]:
    """`/` read-only + private /tmp; entries in `rw` are writable; entries starting with "!" are HIDDEN (emptied):
    secrets such as ~/.ssh, cloud credentials and tokens are invisible to agents, not merely read-only."""
    cmd = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
           "--die-with-parent", "--new-session"]
    hidden = set()
    for p in rw:
        if p.startswith("!"):
            h = os.path.realpath(os.path.expanduser(p[1:]))   # mount targets must not go through symlinks
            if h in hidden:
                continue
            hidden.add(h)
            if os.path.isdir(h):
                cmd += ["--tmpfs", h]
            elif os.path.exists(h):
                cmd += ["--ro-bind", "/dev/null", h]
    for p in [str(cwd), *(x for x in rw if not x.startswith("!"))]:
        p = os.path.expanduser(p)
        if os.path.exists(p):
            cmd += ["--bind", p, p]
    return cmd + ["--chdir", str(cwd), "--"]


class ClaudeCLIProvider(Provider):
    name = "claude-cli"

    def __init__(self, binary: str | None = None):
        self.binary = binary or shutil.which("claude") or "claude"

    def _tools(self, call: AgentCall) -> list[str]:
        tools = [t for t in call.tools if t != "Bash"]
        if "Bash" in call.tools:
            tools += [f"Bash({c} *)" for c in call.bash_allow] + [f"Bash({c})" for c in call.bash_allow]
        return tools

    def command(self, call: AgentCall) -> list[str]:
        cmd = [self.binary, "-p", call.prompt,
               "--model", call.model,
               "--output-format", "stream-json", "--verbose",
               "--setting-sources", "project",
               "--strict-mcp-config",
               "--no-session-persistence",
               "--permission-mode", "acceptEdits",
               "--append-system-prompt", call.system_prompt,
               "--json-schema", json.dumps(call.schema),
               *(["--max-budget-usd", f"{call.budget_usd:.2f}"] if call.budget_usd and call.budget_usd > 0 else []),
               "--allowedTools", *self._tools(call)]
        if call.fallback_model:
            cmd += ["--fallback-model", call.fallback_model]
        if call.sandbox_rw is not None and shutil.which("bwrap"):
            cmd = bwrap_prefix(Path(call.cwd), call.sandbox_rw) + cmd
        return cmd

    def run(self, call: AgentCall) -> AgentResult:
        env = dict(os.environ)
        env.update({"ECC_GATEGUARD": "off", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "ORCH_AGENT": call.agent_id})
        t0 = time.time()
        log = None
        if call.log_path:
            Path(call.log_path).parent.mkdir(parents=True, exist_ok=True)
            log = open(call.log_path, "a", buffering=1)
        try:
            proc = subprocess.Popen(self.command(call), cwd=call.cwd, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        except FileNotFoundError:
            return AgentResult(False, {}, model=call.model, error="claude CLI not found", error_class="fatal")
        if callable(call.on_start):
            call.on_start(proc.pid)
        killed = {"timeout": False}

        def watchdog():
            if proc.wait_timeout_event.wait(call.timeout_sec):
                return
            killed["timeout"] = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)   # whole tree: agent + anything it spawned
            except ProcessLookupError:
                pass
        proc.wait_timeout_event = threading.Event()  # type: ignore[attr-defined]
        threading.Thread(target=watchdog, daemon=True).start()
        result: dict = {}
        assert proc.stdout is not None
        for line in proc.stdout:
            if log:
                log.write(line)
            line = line.strip()
            if line.startswith("{") and '"type":"result"' in line.replace(" ", ""):
                try:
                    result = json.loads(line)
                except json.JSONDecodeError:
                    pass
        stderr = proc.stderr.read() if proc.stderr else ""
        proc.wait()
        proc.wait_timeout_event.set()  # type: ignore[attr-defined]
        try:
            os.killpg(proc.pid, signal.SIGKILL)       # reap stragglers (dev servers etc.)
        except (ProcessLookupError, PermissionError):
            pass
        if log:
            log.close()
        dur = time.time() - t0
        if killed["timeout"]:
            return AgentResult(False, {}, model=call.model, duration_sec=dur,
                               error=f"timeout after {call.timeout_sec}s", error_class="timeout")
        if not result:
            err = (stderr or "no output")[-800:]
            transient = any(s in err.lower() for s in ("overloaded", "rate limit", "529", "503", "timeout", "econnreset"))
            return AgentResult(False, {}, model=call.model, duration_sec=dur, error=err,
                               error_class="network" if is_network_error(err) else "transient" if transient else "fatal")
        return self.parse(result, call, dur)

    @staticmethod
    def parse(data: dict, call: AgentCall, dur: float) -> AgentResult:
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
        text = str(data.get("result", ""))
        if "hit your" in text.lower() and "limit" in text.lower():
            res.ok, res.error, res.error_class = False, text[-300:], "quota"   # plan usage limit, not a task failure
            return res
        if not res.ok:
            sub = str(data.get("subtype", ""))
            res.error = f"{sub}: {text[-600:]}"
            if is_network_error(text):
                res.error_class = "network"      # the machine is offline: not the task's failure
            elif "budget" in sub:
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


NETWORK_MARKERS = ("can't reach the api server", "eai_again", "enotfound", "econnrefused", "etimedout", "enetunreach",
                   "getaddrinfo", "network is unreachable", "temporary failure in name resolution", "check your internet")


def is_network_error(text: str) -> bool:
    t = (text or "").lower()
    return any(m in t for m in NETWORK_MARKERS)
