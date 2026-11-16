"""The eval harness, driven by a scripted mock 'organization' that writes a correct solution."""
from pathlib import Path

from orchestrator.evals.harness import run_suite, suites
from orchestrator.providers.mock import MockProvider

from conftest import done, write

CORE = '''import re
def count_words(text, ignore_case=False, stopwords=None):
    out = {}
    for w in re.findall(r"[A-Za-z0-9]+(?:'[A-Za-z0-9]+)*", text):
        w = w.lower() if ignore_case else w
        if stopwords and w in stopwords:
            continue
        out[w] = out.get(w, 0) + 1
    return out
def top_words(counts, n):
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:n]
'''
MAIN = '''import argparse, sys
from .core import count_words, top_words
p = argparse.ArgumentParser(); p.add_argument("--top", type=int, default=10); p.add_argument("--ignore-case", action="store_true")
p.add_argument("--stopwords"); p.add_argument("files", nargs="*")
a = p.parse_args()
try:
    text = "".join(open(f).read() for f in a.files) if a.files else sys.stdin.read()
except OSError as e:
    print(f"wordfreq: {e}", file=sys.stderr); sys.exit(2)
for w, c in top_words(count_words(text, a.ignore_case), a.top):
    print(f"{w}\\t{c}")
'''


def test_eval_harness_scores_hidden_tests(tmp_path):
    assert "wordfreq" in suites()
    mock = MockProvider()

    def discovery(c):
        for f in ("VISION", "REQUIREMENTS", "SCOPE", "ROADMAP", "ARCHITECTURE", "STATUS", "RISKS", "SUCCESS_CRITERIA"):
            write(c, f"PROJECT_{f}.md", f"# {f}\nM1\n")
        return done("spec")
    mock.on(lambda c: c.purpose == "work" and c.department == "product", discovery)
    mock.on(lambda c: c.purpose == "plan", lambda c: {"summary": "p", "milestones": [{"id": "M1", "title": "core", "tasks": [
        {"ref": "a", "title": "wordfreq core and CLI", "description": "d", "department": "backend", "acceptance": ["x"],
         "risk": "low", "complexity": 2, "paths": ["project-source/wordfreq"]}]}]})

    def build(c):
        write(c, "project-source/wordfreq/wordfreq/__init__.py", "")
        write(c, "project-source/wordfreq/wordfreq/core.py", CORE)
        write(c, "project-source/wordfreq/wordfreq/__main__.py", MAIN)
        return done("built")
    mock.on(lambda c: c.purpose == "work" and c.department == "backend", build)
    # project-source/wordfreq/** is claimed by no department -> backend writes it as default code owner
    rec = run_suite("wordfreq", provider=mock, max_usd=50.0, results_file=tmp_path / "r.jsonl",
                    policy_overrides={"routing": {"provider": "mock", "tiers": {"mock": {"cheap": "m", "standard": "m",
                                                                                         "strong": "m"}}},
                                      "dept_tests": [], "integration": {"command": ""}})
    assert rec["error"] is None, rec
    assert (tmp_path / "r.jsonl").exists()
    assert rec["hidden_total"] == 5 and rec["hidden_passed"] == 5 and rec["pass_rate"] == 1.0
