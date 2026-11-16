"""Runs third-party coding-agent CLIs that already edit files headless (codex, gemini, opencode, aider, ...).

Each CLI is a small declarative spec: binary, argv template ({prompt} {model} {cwd} placeholders) and extra env.
IMPORTANT: the flags below were written from each tool's documented headless mode and are NOT verified here
(none of these CLIs is installed in CI). Flags differ between tool versions: check `<cli> --help` for the
installed version and override `argv` / `binary` / `env` in `[providers.<name>]` of policy.toml.

Structured output protocol: the prompt instructs the agent to write its final JSON result (matching
`call.schema`) to `.orch-result.json` in the worktree root. The provider reads and validates it (required keys),
then deletes it in all cases, so it can never be committed. stdout+stderr are streamed into `call.log_path`
wrapped as assistant text events, so the dashboard transcript view works unchanged.

Process handling mirrors claude_cli: own session, optional bubblewrap sandbox, on_start(pid) so humans can stop
the run, wall-clock timeout that kills the whole process group, and a final group kill to reap stragglers.
Cost is not reported by these CLIs, so `cost_usd` is 0 and `budget_usd` cannot be enforced here: rely on the
CLI's own limits and on the organization/department budgets."""
from __future__ import annotations

import collections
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
from .claude_cli import bwrap_prefix

RESULT_FILE = ".orch-result.json"

# Verify against the installed CLI version (see module docstring).
SPECS: dict[str, dict] = {
    # OpenAI Codex CLI: non-interactive `codex exec`; --full-auto = workspace-write sandbox + no approvals.
    "codex": {"binary": "codex",
              "argv": ["exec", "--model", "{model}", "--full-auto", "--skip-git-repo-check", "--cd", "{cwd}", "{prompt}"]},
    # Google Gemini CLI: -p runs one prompt headless; --yolo auto-approves tool calls.
    "gemini": {"binary": "gemini", "argv": ["--model", "{model}", "--yolo", "--prompt", "{prompt}"]},
    # opencode: `opencode run` executes one message non-interactively; model is "provider/model".
    "opencode": {"binary": "opencode", "argv": ["run", "--model", "{model}", "{prompt}"]},
    # aider: --message runs one instruction then exits; never let it commit (the orchestrator commits).
    "aider": {"binary": "aider",
              "argv": ["--model", "{model}", "--yes-always", "--no-auto-commits", "--no-check-update",
                       "--no-show-model-warnings", "--no-pretty", "--message", "{prompt}"]},
}

QUOTA_HINTS = ("usage limit", "quota exceeded", "exceeded your current quota", "insufficient_quota", "hit your limit")
TRANSIENT_HINTS = ("rate limit", "429", "overloaded", "503", "502", "timed out", "econnreset", "connection reset")


def result_instructions(schema: dict) -> str:
    req = schema.get("required", [])
    return ("\n\n# Final result (mandatory)\nWhen the work is complete, write your final result as ONE JSON object "
            f"to the file `{RESULT_FILE}` in the repository root (the current working directory). It must match "
            f"this JSON schema; required keys: {', '.join(req) or '(none)'}.\n```json\n{json.dumps(schema)}\n```\n"
            f"Do not commit `{RESULT_FILE}` and do not git commit anything yourself.")


class AgentCLIProvider(Provider):
    name = "agent-cli"

    def __init__(self, cli: str = "codex", binary: str | None = None, argv: list[str] | None = None,
                 env: dict | None = None, label: str | None = None, **_ignored):
        spec = SPECS.get(cli, {})
        if not spec and not argv:
            raise ValueError(f"unknown agent CLI {cli!r}: give `argv` in its [providers] entry")
        self.cli = cli
        self.binary = binary or spec.get("binary") or cli
        self.argv = list(argv or spec["argv"])
        self.env = {str(k): str(v) for k, v in (env or {}).items()}
        self.name = label or f"agent-cli:{cli}"

    def full_prompt(self, call: AgentCall) -> str:
        return f"{call.system_prompt}\n\n# Task\n{call.prompt}{result_instructions(call.schema)}"

    def command(self, call: AgentCall) -> list[str]:
        vals = {"prompt": self.full_prompt(call), "model": call.model, "cwd": str(call.cwd)}
        # Substitute whole-arg placeholders without str.format so braces in the prompt are safe.
        args = []
        for a in self.argv:
            if a in ("{prompt}", "{model}", "{cwd}"):
                args.append(vals[a[1:-1]])
                continue
            for k in ("model", "cwd", "prompt"):     # prompt last: its text is never re-scanned
                a = a.replace("{" + k + "}", vals[k])
            args.append(a)
        cmd = [shutil.which(self.binary) or self.binary, *args]
        if call.sandbox_rw is not None and shutil.which("bwrap"):
            cmd = bwrap_prefix(Path(call.cwd), call.sandbox_rw) + cmd
        return cmd

    @staticmethod
    def _exclude(cwd: Path) -> None:
        """Best effort: keep the result file out of `git add -A` even if deletion were skipped."""
        try:
            p = subprocess.run(["git", "rev-parse", "--git-path", "info/exclude"], cwd=cwd, capture_output=True,
                               text=True, timeout=10)
            if p.returncode != 0:
                return
            ex = Path(p.stdout.strip())
            ex = ex if ex.is_absolute() else Path(cwd) / ex
            text = ex.read_text() if ex.exists() else ""
            if RESULT_FILE not in text.split():
                ex.parent.mkdir(parents=True, exist_ok=True)
                with open(ex, "a") as f:
                    f.write(("" if text.endswith("\n") or not text else "\n") + RESULT_FILE + "\n")
        except (OSError, subprocess.SubprocessError):
            pass

    def run(self, call: AgentCall) -> AgentResult:
        cwd = Path(call.cwd)
        result_path = cwd / RESULT_FILE
        result_path.unlink(missing_ok=True)          # never trust a stale result
        self._exclude(cwd)
        env = dict(os.environ)
        env.update({"ORCH_AGENT": call.agent_id, "NO_COLOR": "1", "CI": "1", **self.env})
        t0 = time.time()
        log = None
        if call.log_path:
            Path(call.log_path).parent.mkdir(parents=True, exist_ok=True)
            log = open(call.log_path, "a", buffering=1)
        try:
            return self._run(call, cwd, result_path, env, t0, log)
        finally:
            result_path.unlink(missing_ok=True)
            if log:
                log.close()

    def _run(self, call: AgentCall, cwd: Path, result_path: Path, env: dict, t0: float, log) -> AgentResult:
        def emit(obj: dict) -> None:
            if log:
                log.write(json.dumps(obj) + "\n")

        emit({"type": "system", "subtype": "init", "model": call.model, "provider": self.name})
        try:
            proc = subprocess.Popen(self.command(call), cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    errors="replace", start_new_session=True)
        except FileNotFoundError:
            return AgentResult(False, {}, model=call.model, error=f"{self.binary} CLI not found", error_class="fatal")
        if callable(call.on_start):
            call.on_start(proc.pid)
        done = threading.Event()
        killed = {"timeout": False}

        def watchdog():
            if done.wait(call.timeout_sec):
                return
            killed["timeout"] = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        threading.Thread(target=watchdog, daemon=True).start()
        tail: collections.deque[str] = collections.deque(maxlen=60)
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip("\n")
            tail.append(line)
            if line.strip():
                emit({"type": "assistant", "message": {"content": [{"type": "text", "text": line[:4000]}]}})
        proc.wait()
        done.set()
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        dur = time.time() - t0
        text = "\n".join(tail)
        low = text.lower()

        def end(res: AgentResult) -> AgentResult:
            emit({"type": "result", "subtype": "success" if res.ok else f"error_{res.error_class}",
                  "is_error": not res.ok, "result": (res.error or "")[-1000:], "structured_output": res.output or None,
                  "num_turns": 1, "duration_ms": int(dur * 1000), "total_cost_usd": 0.0})
            return res

        if killed["timeout"]:
            return end(AgentResult(False, {}, model=call.model, duration_sec=dur,
                                   error=f"timeout after {call.timeout_sec}s", error_class="timeout"))
        out = None
        if result_path.is_file():
            try:
                out = json.loads(result_path.read_text())
            except (json.JSONDecodeError, OSError) as e:
                return end(AgentResult(False, {}, text=text[-4000:], model=call.model, duration_sec=dur,
                                       error=f"{RESULT_FILE} is not valid JSON: {e}", error_class="invalid_output"))
        if out is None:
            if any(h in low for h in QUOTA_HINTS):
                cls = "quota"
            elif proc.returncode != 0 and any(h in low for h in TRANSIENT_HINTS):
                cls = "transient"
            elif proc.returncode != 0:
                cls = "fatal"
            else:
                cls = "invalid_output"
            return end(AgentResult(False, {}, text=text[-4000:], model=call.model, duration_sec=dur,
                                   error=f"exit {proc.returncode}, no {RESULT_FILE}: {text[-600:]}", error_class=cls))
        if not isinstance(out, dict):
            return end(AgentResult(False, {}, text=text[-4000:], model=call.model, duration_sec=dur,
                                   error=f"{RESULT_FILE} must hold a JSON object", error_class="invalid_output"))
        missing = [k for k in call.schema.get("required", []) if k not in out]
        if missing:
            return end(AgentResult(False, {}, text=text[-4000:], model=call.model, duration_sec=dur,
                                   error=f"{RESULT_FILE} missing required keys {missing}", error_class="invalid_output"))
        return end(AgentResult(True, out, text=text[-4000:], model=call.model, duration_sec=dur))
