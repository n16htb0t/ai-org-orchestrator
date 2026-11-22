"""Agent loop over any OpenAI-compatible Chat Completions endpoint (stdlib HTTP only).

Works with OpenAI, Ollama (http://localhost:11434/v1), OpenRouter, Groq, Gemini's OpenAI-compatible endpoint,
vLLM, LM Studio, ... The model edits the task worktree through the confined tools in `tools.py` and ends the
run by calling `submit`, whose parameters are the call's JSON schema (structured output).

Policy config (`[providers.<name>]`, type = "openai-compat"):
  base_url       e.g. "https://api.openai.com/v1"
  api_key_env    name of the env var holding the key; omit for local servers
  headers        extra HTTP headers (e.g. OpenRouter's HTTP-Referer / X-Title)
  prices         { "<model>" = [usd_per_mtok_in, usd_per_mtok_out] }; unknown models cost 0 (local)
  max_turns      model round-trips per call (default 60)
  max_tokens     completion cap per round-trip (optional)
  request_timeout_sec  per HTTP request (default 300)
  tool_choice    "auto" (default) or "required" where the server supports it
The transcript is written to `call.log_path` in the same stream-json shapes the Claude CLI emits, so the
dashboard renders it unchanged."""
from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.request
from pathlib import Path

from ..core.models import AgentResult
from .base import AgentCall, Provider
from .tools import Workspace, _cut

QUOTA_HINTS = ("insufficient_quota", "quota exceeded", "exceeded your current quota", "usage limit",
               "hit your limit", "billing", "credit balance")

PROTOCOL = ("\n\n# Tools\nYou work inside the repository root through the provided tools (paths are relative to "
            "it). Keep tool output small: read only what you need, use grep/list_files first. When the work is "
            "complete, call the `submit` tool exactly once with the final structured result; do not answer in "
            "plain text.")


class HTTPFail(Exception):
    def __init__(self, error_class: str, msg: str):
        super().__init__(msg)
        self.error_class, self.msg = error_class, msg


class OpenAICompatProvider(Provider):
    name = "openai-compat"

    def __init__(self, base_url: str = "https://api.openai.com/v1", api_key_env: str | None = "OPENAI_API_KEY",
                 headers: dict | None = None, prices: dict | None = None, max_turns: int = 60,
                 max_tokens: int | None = None, request_timeout_sec: int = 300, tool_choice: str = "auto",
                 label: str | None = None, **_ignored):
        self.base_url = base_url.rstrip("/")
        self.api_key_env = api_key_env
        self.headers = dict(headers or {})
        self.prices = {k: tuple(v) for k, v in (prices or {}).items()}
        self.max_turns = int(max_turns)
        self.max_tokens = max_tokens
        self.request_timeout = int(request_timeout_sec)
        self.tool_choice = tool_choice
        if label:
            self.name = label

    # ------------------------------------------------------------------ http
    def _post(self, body: dict, timeout: float) -> dict:
        headers = {"content-type": "application/json", **self.headers}
        if self.api_key_env:
            key = os.environ.get(self.api_key_env)
            if not key:
                raise HTTPFail("fatal", f"{self.api_key_env} not set")
            headers["authorization"] = f"Bearer {key}"
        req = urllib.request.Request(f"{self.base_url}/chat/completions", data=json.dumps(body).encode(),
                                     headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            text = ""
            try:
                text = e.read().decode(errors="replace")[:600]
            except Exception:
                pass
            low = text.lower()
            if any(h in low for h in QUOTA_HINTS):
                raise HTTPFail("quota", f"HTTP {e.code}: {text}")
            if e.code == 429 or e.code >= 500:
                raise HTTPFail("transient", f"HTTP {e.code}: {text}")
            if e.code in (401, 403):
                raise HTTPFail("fatal", f"HTTP {e.code} (auth): {text}")
            if e.code == 402:
                raise HTTPFail("quota", f"HTTP 402: {text}")
            raise HTTPFail("fatal", f"HTTP {e.code}: {text}")
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
            raise HTTPFail("transient", f"connection error: {e}")
        except json.JSONDecodeError as e:
            raise HTTPFail("transient", f"bad JSON from server: {e}")

    def cost(self, model: str, tin: int, tout: int) -> float:
        p = self.prices.get(model)
        if p is None:
            p = next((v for k, v in self.prices.items() if k in model), (0.0, 0.0))
        return (tin * float(p[0]) + tout * float(p[1])) / 1e6

    # ------------------------------------------------------------------ loop
    @staticmethod
    def _submit_spec(schema: dict) -> dict:
        params = schema if schema.get("type") == "object" else {"type": "object", "properties": {}}
        return {"type": "function", "function": {"name": "submit",
                                                 "description": "Submit the final structured result. Ends the task.",
                                                 "parameters": params}}

    @staticmethod
    def _missing(schema: dict, out: dict) -> list[str]:
        return [k for k in schema.get("required", []) if k not in out]

    def run(self, call: AgentCall) -> AgentResult:
        t0 = time.time()
        deadline = t0 + call.timeout_sec
        ws = Workspace(Path(call.cwd), call.tools, call.bash_allow, call.sandbox_rw,
                       bash_timeout=min(600, call.timeout_sec), on_start=call.on_start)
        tools = ws.specs() + [self._submit_spec(call.schema)]
        messages: list[dict] = [{"role": "system", "content": call.system_prompt + PROTOCOL},
                                {"role": "user", "content": call.prompt}]
        log = None
        if call.log_path:
            Path(call.log_path).parent.mkdir(parents=True, exist_ok=True)
            log = open(call.log_path, "a", buffering=1)
        usage = {"in": 0, "out": 0, "cached": 0}
        state = {"cost": 0.0, "turns": 0, "model": call.model}

        def emit(obj: dict) -> None:
            if log:
                log.write(json.dumps(obj) + "\n")

        def finish(ok: bool, output: dict, subtype: str, error: str | None = None, cls: str | None = None,
                   text: str = "") -> AgentResult:
            dur = time.time() - t0
            emit({"type": "result", "subtype": subtype, "is_error": not ok, "result": (error or text)[-2000:],
                  "structured_output": output or None, "num_turns": state["turns"], "duration_ms": int(dur * 1000),
                  "total_cost_usd": state["cost"], "provider": self.name,
                  "usage": {"input_tokens": usage["in"], "output_tokens": usage["out"],
                            "cache_read_input_tokens": usage["cached"]}})
            if log:
                log.close()
            return AgentResult(ok, output if ok else {}, text=(text or error or "")[-4000:], model=state["model"],
                               input_tokens=usage["in"] - usage["cached"], output_tokens=usage["out"],
                               cache_read_tokens=usage["cached"], cost_usd=state["cost"], duration_sec=dur,
                               error=error, error_class=cls)

        emit({"type": "system", "subtype": "init", "model": call.model, "provider": self.name, "cwd": str(call.cwd)})
        nudged = 0
        try:
            while True:
                if state["turns"] >= self.max_turns:
                    return finish(False, {}, "error_max_turns", f"max_turns ({self.max_turns}) reached", "invalid_output")
                if call.budget_usd and state["cost"] >= call.budget_usd:     # checked before each paid round-trip
                    return finish(False, {}, "error_max_budget_usd",
                                  f"budget ${call.budget_usd:.2f} exhausted (${state['cost']:.4f})", "budget")
                remaining = deadline - time.time()
                if remaining <= 1:
                    return finish(False, {}, "error_timeout", f"timeout after {call.timeout_sec}s", "timeout")
                body: dict = {"model": call.model, "messages": messages, "tools": tools, "tool_choice": self.tool_choice}
                if self.max_tokens:
                    body["max_tokens"] = int(self.max_tokens)
                try:
                    data = self._post(body, min(remaining, self.request_timeout))
                except HTTPFail as e:
                    if e.error_class == "transient" and time.time() >= deadline - 1:
                        return finish(False, {}, "error_timeout", f"timeout after {call.timeout_sec}s", "timeout")
                    return finish(False, {}, "error_during_execution", e.msg, e.error_class)
                state["turns"] += 1
                state["model"] = data.get("model") or call.model
                u = data.get("usage") or {}
                tin, tout = int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)
                usage["in"] += tin
                usage["out"] += tout
                usage["cached"] += int((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
                state["cost"] += self.cost(call.model, tin, tout)
                choices = data.get("choices") or []
                if not choices:
                    err = json.dumps(data.get("error") or data)[:600]
                    cls = "quota" if any(h in err.lower() for h in QUOTA_HINTS) else "transient"
                    return finish(False, {}, "error_during_execution", f"no choices: {err}", cls)
                msg = choices[0].get("message") or {}
                content = msg.get("content") or ""
                calls = msg.get("tool_calls") or []
                blocks: list[dict] = []
                if content.strip():
                    blocks.append({"type": "text", "text": content})
                parsed: list[tuple[str, str, dict | None, str]] = []
                for tc in calls:
                    fn = tc.get("function") or {}
                    raw = fn.get("arguments") or "{}"
                    try:
                        args = json.loads(raw) if isinstance(raw, str) else dict(raw)
                        err = ""
                    except (json.JSONDecodeError, TypeError, ValueError) as e:
                        args, err = None, f"arguments are not valid JSON: {e}"
                    parsed.append((tc.get("id") or f"call_{state['turns']}_{len(parsed)}", fn.get("name", ""), args, err))
                    blocks.append({"type": "tool_use", "id": parsed[-1][0], "name": fn.get("name", ""),
                                   "input": args if isinstance(args, dict) else {"raw": str(raw)[:500]}})
                emit({"type": "assistant", "message": {"role": "assistant", "content": blocks}})
                low = content.lower()
                if not calls and "hit your" in low and "limit" in low:
                    return finish(False, {}, "error_during_execution", content[-300:], "quota")
                assistant = {"role": "assistant", "content": content or None}
                if calls:
                    assistant["tool_calls"] = [
                        {"id": pid, "type": "function",
                         "function": {"name": name, "arguments": json.dumps(a) if isinstance(a, dict) else "{}"}}
                        for pid, name, a, _ in parsed]
                messages.append(assistant)
                if not calls:
                    # Weak/local models sometimes answer with bare JSON instead of calling submit.
                    out = _json_object(content)
                    if out is not None and not self._missing(call.schema, out):
                        return finish(True, out, "success", text=content)
                    if nudged >= 2:
                        return finish(False, {}, "error_no_submit", "model stopped without calling submit",
                                      "invalid_output", text=content)
                    nudged += 1
                    messages.append({"role": "user", "content": "Continue. When finished you must call the `submit` "
                                                                "tool with the structured result."})
                    continue
                results: list[dict] = []
                submitted: dict | None = None
                for pid, name, args, err in parsed:
                    if err:
                        out_text, is_err = err, True
                    elif name == "submit":
                        missing = self._missing(call.schema, args or {})
                        if missing:
                            out_text, is_err = f"submit rejected: missing required keys {missing}", True
                        else:
                            submitted, out_text, is_err = args, "submitted", False
                    else:
                        out_text, is_err = ws.run(name, args or {}, timeout=max(1.0, deadline - time.time()))
                    results.append({"type": "tool_result", "tool_use_id": pid, "content": _cut(out_text, 4000),
                                    "is_error": is_err})
                    messages.append({"role": "tool", "tool_call_id": pid, "content": out_text})
                emit({"type": "user", "message": {"role": "user", "content": results}})
                if submitted is not None:
                    return finish(True, submitted, "success", text=content)
                if ws.stopped:
                    return finish(False, {}, "error_during_execution", "stopped by a human", "fatal")
        except Exception as e:      # never leak an exception into the engine; keep the transcript closed
            return finish(False, {}, "error_during_execution", f"{type(e).__name__}: {e}", "fatal")


def _json_object(text: str) -> dict | None:
    s = text.strip()
    if s.startswith("```"):
        s = s.strip("`")
        s = s[s.find("{"):] if "{" in s else s
    a, b = s.find("{"), s.rfind("}")
    if a < 0 or b <= a:
        return None
    try:
        v = json.loads(s[a: b + 1])
    except json.JSONDecodeError:
        return None
    return v if isinstance(v, dict) else None
