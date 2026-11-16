"""Direct Messages API provider (stdlib HTTP). Text-only: suited to planning/decomposition/review where the
agent returns structured JSON. File-editing work uses claude-cli. Requires ANTHROPIC_API_KEY."""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

from ..core.models import AgentResult
from .base import AgentCall, Provider

PRICES = {"haiku": (1.0, 5.0), "sonnet": (3.0, 15.0), "opus": (5.0, 25.0)}  # USD / MTok, approximate


class AnthropicAPIProvider(Provider):
    name = "anthropic-api"

    def run(self, call: AgentCall) -> AgentResult:
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            return AgentResult(False, {}, model=call.model, error="ANTHROPIC_API_KEY not set", error_class="fatal")
        body = {
            "model": call.model, "max_tokens": 8000,
            "system": [{"type": "text", "text": call.system_prompt, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": call.prompt}],
            "tools": [{"name": "submit", "description": "Submit the final structured result.", "input_schema": call.schema}],
            "tool_choice": {"type": "tool", "name": "submit"},
        }
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps(body).encode(),
                                     headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                                              "content-type": "application/json"})
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=call.timeout_sec) as r:
                data = json.loads(r.read())
        except urllib.error.HTTPError as e:
            cls = "transient" if e.code in (429, 500, 502, 503, 529) else "fatal"
            return AgentResult(False, {}, model=call.model, error=f"HTTP {e.code}", error_class=cls)
        except (urllib.error.URLError, TimeoutError) as e:
            return AgentResult(False, {}, model=call.model, error=str(e), error_class="transient")
        out = next((b["input"] for b in data.get("content", []) if b.get("type") == "tool_use"), {})
        u = data.get("usage", {})
        fam = next((k for k in PRICES if k in call.model), "sonnet")
        pin, pout = PRICES[fam]
        cost = (u.get("input_tokens", 0) * pin + u.get("output_tokens", 0) * pout) / 1e6
        return AgentResult(bool(out), out, model=call.model, input_tokens=u.get("input_tokens", 0),
                           output_tokens=u.get("output_tokens", 0),
                           cache_read_tokens=u.get("cache_read_input_tokens", 0),
                           cache_write_tokens=u.get("cache_creation_input_tokens", 0), cost_usd=cost,
                           duration_sec=time.time() - t0,
                           error=None if out else "no tool output", error_class=None if out else "invalid_output")
