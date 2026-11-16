"""Multi-provider support: OpenAI-compatible agent loop, third-party agent CLIs, provider routing and failover."""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from conftest import PLAN, make_policy
from orchestrator.core.engine import Orchestrator
from orchestrator.core.models import AgentResult
from orchestrator.dashboard.server import parse_transcript
from orchestrator.gitops.git import Git
from orchestrator.providers.agent_cli import RESULT_FILE, AgentCLIProvider
from orchestrator.providers.base import AgentCall, ProviderPool, get_provider
from orchestrator.providers.mock import MockProvider
from orchestrator.providers.openai_compat import OpenAICompatProvider
from orchestrator.providers.tools import Workspace, bash_allowed
from orchestrator.routing.router import ModelRouter
from orchestrator.scaffold.scaffold import scaffold

SCHEMA = {"type": "object", "properties": {"status": {"type": "string"}, "summary": {"type": "string"}},
          "required": ["status", "summary"]}


# ------------------------------------------------------------------ fake OpenAI server
class FakeOpenAI:
    """Scripted Chat Completions server. `script` is a list of responses: (status, body) or a list of tool calls."""

    def __init__(self, script):
        self.script = list(script)
        self.requests: list[dict] = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                fake.requests.append({"path": self.path, "body": body, "auth": self.headers.get("authorization")})
                i = min(len(fake.requests) - 1, len(fake.script) - 1)
                step = fake.script[i]
                status, payload = step if isinstance(step, tuple) else (200, fake.completion(step, i))
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @staticmethod
    def completion(calls, i):
        tcs = [{"id": f"c{i}_{j}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
               for j, (n, a) in enumerate(calls)]
        return {"model": "fake-model", "choices": [{"message": {"role": "assistant", "content": f"step {i}",
                                                                "tool_calls": tcs}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 100}}

    def close(self):
        self.httpd.shutdown()


@pytest.fixture
def server():
    made = []

    def make(script):
        s = FakeOpenAI(script)
        made.append(s)
        return s
    yield make
    for s in made:
        s.close()


def make_call(tmp_path, **kw):
    cwd = tmp_path / "wt"
    cwd.mkdir(exist_ok=True)
    (cwd / "README.md").write_text("hello\n")
    base = dict(agent_id="be-1", department="backend", system_prompt="You are a dev.", prompt="Do the task.",
                cwd=cwd, model="fake-model", fallback_model=None, schema=SCHEMA,
                tools=["Read", "Write", "Edit", "Glob", "Grep", "Bash"], bash_allow=["echo", "ls", "git status"],
                budget_usd=1.0, timeout_sec=60, log_path=tmp_path / "logs" / "run.jsonl", sandbox_rw=None)
    base.update(kw)
    return AgentCall(**base)


# ------------------------------------------------------------------ openai-compat
def test_openai_compat_agent_loop(tmp_path, server):
    srv = server([
        [("list_files", {"glob": "**/*"})],
        [("write_file", {"path": "src/a.py", "content": "x = 1\n"})],
        [("edit_file", {"path": "src/a.py", "old": "x = 1", "new": "x = 2"})],
        [("bash", {"command": "echo hello && ls src"})],
        [("bash", {"command": "echo hi; rm -rf /"})],
        [("write_file", {"path": "../escape.txt", "content": "bad"}),
         ("write_file", {"path": str(tmp_path / "abs.txt"), "content": "bad"})],
        [("submit", {"status": "done", "summary": "wrote a.py"})],
    ])
    os.environ["FAKE_OAI_KEY"] = "sk-test"
    prov = OpenAICompatProvider(base_url=srv.url, api_key_env="FAKE_OAI_KEY", prices={"fake-model": [1.0, 2.0]},
                                headers={"X-Title": "t"})
    call = make_call(tmp_path)
    res = prov.run(call)
    assert res.ok, res.error
    assert res.output == {"status": "done", "summary": "wrote a.py"}
    assert (call.cwd / "src/a.py").read_text() == "x = 2\n"
    assert not (tmp_path / "escape.txt").exists() and not (tmp_path / "abs.txt").exists()
    assert res.input_tokens == 7000 and res.output_tokens == 700
    assert res.cost_usd == pytest.approx(7 * (1000 * 1.0 + 100 * 2.0) / 1e6)
    assert srv.requests[0]["auth"] == "Bearer sk-test" and srv.requests[0]["path"] == "/v1/chat/completions"
    first = srv.requests[0]["body"]
    names = [t["function"]["name"] for t in first["tools"]]
    assert set(names) == {"read_file", "write_file", "edit_file", "list_files", "grep", "bash", "submit"}
    assert next(t for t in first["tools"] if t["function"]["name"] == "submit")["function"]["parameters"] == SCHEMA
    assert first["messages"][0]["role"] == "system" and first["messages"][1]["content"] == "Do the task."
    tool_msgs = [m for m in srv.requests[-1]["body"]["messages"] if m["role"] == "tool"]
    assert "README.md" in tool_msgs[0]["content"]
    assert "hello" in tool_msgs[3]["content"] and "[exit 0]" in tool_msgs[3]["content"]
    assert "command refused" in tool_msgs[4]["content"]
    assert "outside the repository" in tool_msgs[5]["content"] and "outside the repository" in tool_msgs[6]["content"]
    # transcript: valid JSONL in the stream-json shapes the dashboard understands
    lines = [json.loads(x) for x in Path(call.log_path).read_text().splitlines()]
    assert lines[-1]["type"] == "result" and lines[-1]["subtype"] == "success"
    assert lines[-1]["structured_output"] == res.output
    steps = parse_transcript(str(call.log_path))
    kinds = [s["k"] for s in steps]
    assert kinds[0] == "start" and kinds[-1] == "end" and "tool" in kinds and "err" in kinds and "out" in kinds
    assert any(s["k"] == "tool" and s["tool"] == "bash" and "echo hello" in s["text"] for s in steps)


def test_openai_compat_error_classes(tmp_path, server):
    cases = [((429, {"error": {"message": "slow down"}}), "transient"),
             ((503, {"error": "down"}), "transient"),
             ((401, {"error": "bad key"}), "fatal"),
             ((403, {"error": "forbidden"}), "fatal"),
             ((429, {"error": {"code": "insufficient_quota", "message": "You exceeded your current quota"}}), "quota")]
    for resp, cls in cases:
        srv = server([resp])
        res = OpenAICompatProvider(base_url=srv.url, api_key_env=None).run(make_call(tmp_path))
        assert not res.ok and res.error_class == cls, (resp, res.error)
    missing = OpenAICompatProvider(base_url="http://127.0.0.1:9/v1", api_key_env="NOPE_NOT_SET_KEY")
    assert missing.run(make_call(tmp_path)).error_class == "fatal"
    down = OpenAICompatProvider(base_url="http://127.0.0.1:9/v1", api_key_env=None)   # nothing listening
    assert down.run(make_call(tmp_path)).error_class == "transient"


def test_openai_compat_budget_and_turn_limits(tmp_path, server):
    srv = server([[("list_files", {"glob": "*"})]])          # never submits
    prov = OpenAICompatProvider(base_url=srv.url, api_key_env=None, prices={"fake-model": [100.0, 100.0]})
    res = prov.run(make_call(tmp_path, budget_usd=0.25))      # each turn costs $0.11
    assert not res.ok and res.error_class == "budget" and res.cost_usd >= 0.25
    assert len(srv.requests) == 3
    res = OpenAICompatProvider(base_url=srv.url, api_key_env=None, max_turns=2).run(make_call(tmp_path))
    assert res.error_class == "invalid_output" and "max_turns" in res.error


def test_openai_compat_submit_validation_and_bare_json(tmp_path, server):
    srv = server([[("submit", {"status": "done"})], [("submit", {"status": "done", "summary": "ok"})]])
    res = OpenAICompatProvider(base_url=srv.url, api_key_env=None).run(make_call(tmp_path))
    assert res.ok and res.output["summary"] == "ok"
    assert "missing required keys" in srv.requests[1]["body"]["messages"][-1]["content"]
    bare = {"model": "m", "choices": [{"message": {"role": "assistant",
                                                   "content": '```json\n{"status": "done", "summary": "s"}\n```'}}],
            "usage": {}}
    srv2 = server([(200, bare)])
    res = OpenAICompatProvider(base_url=srv2.url, api_key_env=None).run(make_call(tmp_path))
    assert res.ok and res.output == {"status": "done", "summary": "s"}


@pytest.mark.skipif(not __import__("shutil").which("bwrap"), reason="bubblewrap not installed")
def test_bash_tool_runs_in_os_sandbox(tmp_path):
    ws = Workspace(tmp_path, ["Bash"], ["touch"], sandbox_rw=[])
    assert "[exit 0]" in ws.run("bash", {"command": "touch inside.txt"})[0] and (tmp_path / "inside.txt").exists()
    outside = Path.home() / f".orch-sandbox-probe-{os.getpid()}"
    out, _ = ws.run("bash", {"command": f"touch {outside}"})
    assert "[exit 0]" not in out and not outside.exists()


def test_tools_confinement(tmp_path):
    ws = Workspace(tmp_path, ["Read", "Glob", "Grep"])
    assert "write_file" not in [s["function"]["name"] for s in ws.specs()]
    assert ws.run("write_file", {"path": "a", "content": "x"})[1] is True       # not granted
    assert ws.run("bash", {"command": "ls"})[1] is True
    (tmp_path / "in.txt").write_text("needle\n")
    os.symlink("/etc", tmp_path / "link")
    assert "outside" in ws.run("read_file", {"path": "link/hostname"})[0]
    assert "outside" in ws.run("read_file", {"path": "/etc/hostname"})[0]
    assert "needle" in ws.run("read_file", {"path": str(tmp_path / "in.txt")})[0]     # absolute inside cwd is fine
    assert "in.txt:1:needle" in ws.run("grep", {"pattern": "need"})[0]
    allow = ["echo", "ls", "git status", "uv"]
    ok = ["echo hi", "ls -la && echo done", "git status", "uv run pytest -q 2>&1", "echo 'a;b|c' | ls",
          "ls >/dev/null 2>&1"]
    bad = ["rm -rf x", "echo hi; rm -rf x", "echo $(rm x)", "echo `rm x`", "git push", "echo hi > f.txt",
           "ls\nrm x", "FOO=1 rm x", "echo ok || rm x", "(rm x)", "echo hi & rm x", "uvx evil", "cat < /etc/passwd"]
    for c in ok:
        assert bash_allowed(c, allow)[0], c
    for c in bad:
        assert not bash_allowed(c, allow)[0], c


# ------------------------------------------------------------------ agent CLIs
FAKE_CLI = r'''
import json, sys, pathlib
model, prompt = sys.argv[1], sys.argv[2]
print("thinking about", model)
pathlib.Path("made.txt").write_text("from fake cli\n")
assert ".orch-result.json" in prompt and "summary" in prompt
mode = pathlib.Path("MODE").read_text().strip() if pathlib.Path("MODE").exists() else "ok"
if mode == "ok":
    pathlib.Path(".orch-result.json").write_text(json.dumps({"status": "done", "summary": "fake cli did it"}))
elif mode == "partial":
    pathlib.Path(".orch-result.json").write_text(json.dumps({"status": "done"}))
elif mode == "quota":
    print("Error: You exceeded your current quota"); sys.exit(1)
print("finished")
'''


def test_agent_cli_provider(tmp_path):
    script = tmp_path / "fakecli.py"
    script.write_text(FAKE_CLI)
    prov = AgentCLIProvider(cli="fake", binary=sys.executable, argv=[str(script), "{model}", "{prompt}"])
    pids = []
    call = make_call(tmp_path, on_start=pids.append)
    res = prov.run(call)
    assert res.ok, res.error
    assert res.output == {"status": "done", "summary": "fake cli did it"}
    assert (call.cwd / "made.txt").exists() and not (call.cwd / RESULT_FILE).exists()
    assert pids and isinstance(pids[0], int)
    steps = parse_transcript(str(call.log_path))
    assert any("thinking about fake-model" in s["text"] for s in steps) and steps[-1]["k"] == "end"
    (call.cwd / "MODE").write_text("partial")
    res = prov.run(call)
    assert res.error_class == "invalid_output" and not (call.cwd / RESULT_FILE).exists()
    (call.cwd / "MODE").write_text("quota")
    assert prov.run(call).error_class == "quota"
    (call.cwd / "MODE").write_text("none")
    assert prov.run(call).error_class == "invalid_output"


def test_agent_cli_specs_and_timeout(tmp_path):
    call = make_call(tmp_path, prompt="fix {model} braces")
    for cli in ("codex", "gemini", "opencode", "aider"):
        cmd = AgentCLIProvider(cli=cli).command(call)
        assert "fake-model" in cmd and any("fix {model} braces" in a for a in cmd), cli
    slow = AgentCLIProvider(cli="slow", binary=sys.executable, argv=["-c", "import time; time.sleep(30)"])
    res = slow.run(make_call(tmp_path, timeout_sec=1))
    assert res.error_class == "timeout"
    assert AgentCLIProvider(cli="x", binary="definitely-not-installed-cli", argv=["{prompt}"]).run(call).error_class == "fatal"


# ------------------------------------------------------------------ registry, routing, failover
def test_registry_builds_each_type():
    assert get_provider("mock").name == "mock"
    assert get_provider("ollama", {"type": "openai-compat", "base_url": "http://x/v1", "tiers": {}}).name == "ollama"
    assert get_provider("codex", {"type": "agent-cli", "cli": "codex", "enabled": True}).name == "codex"
    fixed = MockProvider()
    pool = ProviderPool({"providers": {"a": {"type": "mock"}}}, fixed=fixed)
    assert pool.get("a") is fixed and pool.get("anything") is fixed
    pool = ProviderPool({"providers": {"a": {"type": "mock"}}})
    assert pool.get("a") is pool.get("a")
    with pytest.raises(ValueError):
        get_provider("nope")


def multi_policy():
    p = make_policy()
    p["providers"] = {
        "alpha": {"type": "mock", "tiers": {"cheap": "a-cheap", "standard": "a-std", "strong": "a-strong"}},
        "beta": {"type": "mock", "tiers": {"cheap": "b-cheap", "standard": "b-std", "strong": "b-strong"}},
        "off": {"type": "mock", "enabled": False, "tiers": {"cheap": "o", "standard": "o", "strong": "o"}},
    }
    p["routing"]["provider"] = "alpha"
    p["routing"]["failover"] = ["alpha", "beta", "off"]
    p["routing"]["department_provider"] = {"qa": "beta", "frontend": "off"}
    return p


def test_router_provider_resolution():
    r = ModelRouter(multi_policy())
    assert r.route("cheap", "work", 1).model == "a-cheap"
    assert r.provider_for("qa") == "beta" and r.provider_for("backend") == "alpha"
    assert r.provider_for("frontend") == "alpha"                     # disabled override ignored
    assert r.provider_chain("backend") == ["alpha", "beta"] and r.provider_chain("qa") == ["beta", "alpha"]
    rt = r.for_provider(r.route("standard", "work", 1), "beta")
    assert (rt.model, rt.fallback, rt.provider) == ("b-std", "b-cheap", "beta")
    assert r.downgrade(rt).model == "b-cheap"
    legacy = ModelRouter(make_policy())                              # routing.provider = "mock" -> legacy tiers
    assert legacy.route("strong", "work", 1).model == "mock-strong" and legacy.provider_chain("x")[0] == "mock"


@pytest.fixture
def multi_org(tmp_path):
    plan = tmp_path / "PLAN.md"
    plan.write_text(PLAN)
    repo = tmp_path / "org"
    scaffold(repo, plan, "Demo")
    Git(repo).init()
    o = Orchestrator(repo, policy=multi_policy())
    o.log = lambda m: None
    alpha, beta = MockProvider(), MockProvider()
    o.providers.register("alpha", alpha)
    o.providers.register("beta", beta)
    return o, alpha, beta


def _call(o, dept_id):
    n = len(o.store.tasks())
    t = o.create_task(title=f"Task {n} for {dept_id}", department=dept_id, milestone="M1", risk="low", complexity=1)
    d = o.registry.dept(dept_id)
    return t, o.call_agent(t, d.lead, d, "work", "do it", {"required": []}, o.repo)


def events(o, type_):
    return [json.loads(e["data"]) for e in o.store.q("SELECT data FROM events WHERE type=?", (type_,))]


def test_department_override_and_failover(multi_org):
    o, alpha, beta = multi_org
    _, res = _call(o, "qa")                                          # department override -> beta
    assert res.ok and len(beta.calls) == 1 and not alpha.calls and beta.calls[0].model.startswith("b-")
    seen = []                                                        # AgentCall is reused: record models live
    alpha.on(lambda c: True, lambda c: (seen.append(c.model),
                                        AgentResult(False, {}, error="HTTP 401", error_class="fatal"))[1])
    beta.on(lambda c: c.department == "backend", lambda c: (seen.append(c.model), {"status": "done"})[1])
    _, res = _call(o, "backend")                                     # alpha fatal -> beta, same tier
    assert res.ok and len(alpha.calls) == 1 and len(beta.calls) == 2
    assert seen[0].startswith("a-") and seen[1] == seen[0].replace("a-", "b-")
    ev = events(o, "provider_failover")
    assert ev and ev[-1]["from_provider"] == "alpha" and ev[-1]["to_provider"] == "beta"


def test_quota_fails_over_then_pauses_on_last(multi_org):
    from orchestrator.core.errors import QuotaPause
    o, alpha, beta = multi_org
    quota = lambda c: AgentResult(False, {}, error="You've hit your limit", error_class="quota")
    alpha.on(lambda c: True, quota)
    _, res = _call(o, "backend")
    assert res.ok and len(beta.calls) == 1                           # quota on alpha -> beta served it
    beta.on(lambda c: True, quota)
    with pytest.raises(QuotaPause):
        _call(o, "backend")
    assert o.control.paused()[0]


def test_transient_exhaustion_fails_over(multi_org):
    o, alpha, beta = multi_org
    alpha.on(lambda c: True, lambda c: AgentResult(False, {}, error="HTTP 503", error_class="transient"))
    _, res = _call(o, "backend")
    retries = int(o.ex["transient_retries"])
    assert res.ok and len(alpha.calls) == retries + 2 and len(beta.calls) == 1


def test_explicit_provider_instance_never_fails_over(org):
    o, mock = org
    mock.on(lambda c: c.purpose == "work", lambda c: AgentResult(False, {}, error="boom", error_class="fatal"))
    t = o.create_task(title="T", department="backend", milestone="M1", risk="low", complexity=1)
    d = o.registry.dept("backend")
    res = o.call_agent(t, d.lead, d, "work", "p", {}, o.repo)
    assert not res.ok and len(mock.calls) == 1 and not events(o, "provider_failover")
