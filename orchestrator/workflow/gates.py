"""Quality gate pipeline. Gates are run by departments independent of the owner; decisions are persisted with the
commit they evaluated. Integration refuses work whose required gates did not all pass for the current attempt."""
from __future__ import annotations

import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..agents import prompts, schemas
from ..core.models import Task, risk_max
from ..permissions.permissions import matches

if TYPE_CHECKING:
    from ..core.engine import Orchestrator

PASS_DECISIONS = {"PASS", "APPROVED", "APPROVED_WITH_CHANGES", "SKIPPED"}
# If the gate department owns the task, an alternate independent department takes the gate.
ALTERNATES = {"qa": "merger-integration", "review": "architecture", "security": "reviewer",
              "supervisor": "project-management"}


@dataclass
class GateOutcome:
    gate: str
    decision: str
    reviewer: str
    notes: str
    issues: list[dict]
    waits_for: list = None          # tasks created for other departments; the owner waits instead of failing

    @property
    def passed(self) -> bool:
        return self.decision in PASS_DECISIONS


def failing_tests(output: str) -> set[str]:
    """pytest/node test ids reported as FAILED/ERROR in an output log."""
    out = set()
    for line in output.splitlines():
        line = line.strip()
        for tag in ("FAILED ", "ERROR "):
            if line.startswith(tag):
                out.add(line[len(tag):].split(" - ")[0].strip())
    return out


class GatePipeline:
    def __init__(self, orch: "Orchestrator"):
        self.o = orch

    # -- risk ------------------------------------------------------------------
    def effective_risk(self, task: Task, changed: list[str]) -> str:
        risk = risk_max(task.risk, self.o.registry.dept(task.department).min_risk)
        # Rules match the files actually changed (not prose), so "crypto token" in a title doesn't force
        # an expensive security review, while touching auth/ or .github/ always does.
        for rule in self.o.policy.get("risk_rules", []):
            if any(re.search(rule["pattern"], p, re.I) for p in changed):
                risk = risk_max(risk, rule["min_risk"])
        return risk

    def required(self, risk: str) -> list[str]:
        """Policy pipeline for the risk level, plus the human reviewer when risk reaches their review level."""
        from ..core.models import RISKS
        gates = list(self.o.policy["gates"][risk])
        level = self.o.human["review_level"]
        if level in RISKS and RISKS.index(risk) >= RISKS.index(level) and "human" not in gates:
            gates.append("human")
        if self.o.policy.get("github", {}).get("ci_gate", True) and self.o.prs.active() and "ci" not in gates:
            gates.insert(1 if gates and gates[0] == "dept_tests" else 0, "ci")
        mode = self.o.human.get("merge_approval", "supervisor")
        if mode == "human" and "human" not in gates:
            gates.append("human")
        elif mode == "supervisor" and "human" not in gates:
            gates.append("supervisor")       # the human outranks the supervisor: a human gate replaces it
        return gates

    # -- run -------------------------------------------------------------------
    def run(self, task: Task, wt: Path, risk: str, attempt: int) -> list[GateOutcome]:
        outcomes = []
        for gate in self.required(risk):
            fn = getattr(self, f"gate_{gate}")
            out = fn(task, wt, attempt)
            sha = self.o.git.sha("HEAD", cwd=wt)
            self.o.store.record_gate(task.id, attempt, gate, out.reviewer, out.decision, sha, out.notes)
            self.o.prs.gate_posted(task, gate, out.decision, out.reviewer, out.notes, out.issues)
            if not out.passed and out.decision != "PENDING":
                self.o.memory.learn_from_rejection(task, gate, out.issues)
            outcomes.append(out)
            if not out.passed:
                break
        return outcomes

    def gate_dept_tests(self, task: Task, wt: Path, attempt: int) -> GateOutcome:
        # a carrier of bundled work (another department's change merged in) also runs those departments' checks
        depts = [task.department] + [p.department for pid in task.result.get("bundled", [])
                                     if (p := self.o.store.get_task(pid))]
        seen: set[str] = set()
        cmds = [c for d in depts for c in self.o.policy.get("dept_tests", [])
                if c["department"] == d and (c["department"], c["command"]) not in seen
                and not seen.add((c["department"], c["command"]))]
        if not cmds:
            return GateOutcome("dept_tests", "SKIPPED", "orchestrator", "no test command configured for department", [])
        notes = []
        for c in cmds:
            when = self.o.layout.expand(c.get("when", ""))
            if when and not (wt / when).exists():
                notes.append(f"skipped ({when} absent)")
                continue
            cmd = self.o.layout.expand(c["command"])
            try:
                p = subprocess.run(self.sandboxed(c["department"], cmd, wt), cwd=wt, capture_output=True, text=True,
                                   timeout=1200)
            except subprocess.TimeoutExpired:
                return GateOutcome("dept_tests", "FAIL", "orchestrator", f"timeout: {cmd}", [])
            if p.returncode != 0 and infra_flake(p.stdout + p.stderr):
                # the check's own containers were not ready / went away: re-run once, it is not the task's failure
                self.o.store.event("check_infra_retry", task.id, "orchestrator", command=cmd[:200])
                time.sleep(float(self.o.ex.get("infra_retry_delay_sec", 10)))
                try:
                    p = subprocess.run(self.sandboxed(c["department"], cmd, wt), cwd=wt, capture_output=True,
                                       text=True, timeout=1200)
                except subprocess.TimeoutExpired:
                    return GateOutcome("dept_tests", "FAIL", "orchestrator", f"timeout: {cmd}", [])
            log_file = self._save_log(task, attempt, "dept_tests", cmd, p.stdout, p.stderr)
            # progress/noise goes to stderr; keep results (stdout) last so they survive truncation
            tail = (p.stderr[-1200:] + "\n--- stdout ---\n" + p.stdout[-2400:]) if p.returncode == 0 else (p.stdout + p.stderr)[-2500:]
            if p.returncode != 0:
                mine = failing_tests(p.stdout + p.stderr)
                base = self._baseline_failures(c["department"], cmd) if mine else None
                if base is not None and mine <= base:
                    # everything that fails here already fails on integration: not this task's fault
                    self._ensure_fix_task(c["department"], base, cmd)
                    notes.append(f"$ {cmd} -> pre-existing failures only ({len(mine)} test(s) also fail on "
                                 f"integration; a fix task exists)\n{tail[-1500:]}")
                    continue
                new_fail = sorted(mine - (base or set())) if mine else []
                excerpt = failure_excerpts(p.stdout + p.stderr, new_fail[:4]) if new_fail else ""
                old_n = len(mine & (base or set())) if mine else 0
                # what the agent needs first: which tests broke and their assertion lines; the command goes last
                detail = ((f"New failures caused by this change: {', '.join(new_fail[:15])}\n" if new_fail else "") +
                          (f"{excerpt}\n" if excerpt else "") +
                          (f"({old_n} other failing test(s) also fail on integration: not yours, ignore them)\n" if old_n else "") +
                          f"Full log: {log_file}\n" + ("" if excerpt else tail))
                return GateOutcome("dept_tests", "FAIL", "orchestrator", f"{detail}\nexit {p.returncode} of: {cmd[:600]}",
                                   [{"severity": "P1", "title": "Department test suite fails", "detail": detail,
                                     "steps": cmd, "expected": "exit 0", "actual": f"exit {p.returncode}"}])
            notes.append(f"$ {cmd} -> ok\n{tail[-2400:]}")
        return GateOutcome("dept_tests", "PASS" if any("-> ok" in n or "pre-existing" in n for n in notes) else "SKIPPED",
                           "orchestrator", "\n".join(notes), [])

    def _save_log(self, task: Task, attempt: int, gate: str, cmd: str, out: str, err: str) -> str:
        """Keep the complete check output (prompts only carry a tail); agents can Read this path."""
        base = getattr(self.o, "state_dir", self.o.repo / ".orch")
        d = Path(base) / "logs" / task.id
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{gate}-a{attempt}.log"
        f.write_text(f"$ {cmd}\n--- stdout ---\n{out}\n--- stderr ---\n{err}\n")
        return str(f)

    def sandboxed(self, department: str, cmd: str, cwd: Path) -> list[str]:
        """Department checks execute code agents wrote (tests, scripts): run them in the agents' OS sandbox. Writes only
        in the worktree + tool caches, secrets hidden; the Docker socket is hidden unless the command itself uses Docker."""
        from ..providers.claude_cli import bwrap_prefix
        rw = self.o.sandbox_for(self.o.registry.dept(department)) if department in self.o.registry.departments else None
        if rw is None:
            return ["sh", "-c", cmd]
        if "docker" not in cmd:
            rw = rw + ["!/var/run/docker.sock", "!/run/docker.sock"]
        return bwrap_prefix(cwd, rw) + ["sh", "-c", cmd]

    def _baseline_failures(self, department: str, cmd: str) -> set[str] | None:
        """Failing test ids of the same command on the current integration head (cached per commit)."""
        import hashlib
        import json as _json
        head = self.o.git.sha(self.o.git.int_ref)
        key = f"baseline:{hashlib.sha1((cmd + head).encode()).hexdigest()[:16]}"
        cached = self.o.store.kv_get(key)
        if cached is not None:
            return set(_json.loads(cached))
        # one baseline run per (command, integration commit): parallel gates wait for it instead of sharing
        # (and resetting/removing) one worktree under each other
        with _BASELINE_LOCKS_GUARD:
            lock = _BASELINE_LOCKS.setdefault(key, threading.Lock())
        with lock:
            cached = self.o.store.kv_get(key)
            if cached is not None:
                return set(_json.loads(cached))
            bid = f"_baseline-{department}-{key[-8:]}"
            try:
                bwt = self.o.git.worktree(bid, f"orch/baseline/{department}-{key[-8:]}")
                self.o.git.run("reset", "-q", "--hard", head, "--", cwd=bwt)
                p = subprocess.run(self.sandboxed(department, cmd, bwt), cwd=bwt, capture_output=True, text=True,
                                   timeout=1200)
                if p.returncode != 0 and infra_flake(p.stdout + p.stderr):
                    time.sleep(float(self.o.ex.get("infra_retry_delay_sec", 10)))
                    p = subprocess.run(self.sandboxed(department, cmd, bwt), cwd=bwt, capture_output=True,
                                       text=True, timeout=1200)
                if p.returncode != 0 and infra_flake(p.stdout + p.stderr):
                    return None                     # unknown baseline: don't cache a broken run
                fails = failing_tests(p.stdout + p.stderr) if p.returncode != 0 else set()
                last_key = f"baseline_last:{hashlib.sha1(cmd.encode()).hexdigest()[:16]}"
                if p.returncode != 0 and not fails:
                    # integration is broken before any test runs (e.g. two migration heads): judge against the last
                    # known baseline instead of treating every existing failure as new (a fix could never pass)
                    last = self.o.store.kv_get(last_key)
                    self.o.store.event("baseline_broken", None, "orchestrator", command=cmd[:200],
                                       tail=(p.stdout + p.stderr)[-300:])
                    return set(_json.loads(last)) if last else None
                self.o.store.kv_set(last_key, _json.dumps(sorted(fails)))
            except Exception:
                return None
            finally:
                self.o.git.remove_worktree(bid)
                self.o.git.run("branch", "-D", f"orch/baseline/{department}-{key[-8:]}", check=False)
            self.o.store.kv_set(key, _json.dumps(sorted(fails)))
            return fails

    def _ensure_fix_task(self, department: str, failures: set[str], cmd: str) -> None:
        if not failures or any(t.title.startswith("Fix failing tests on integration") and t.department == department
                                and t.status not in ("completed", "cancelled", "failed") for t in self.o.store.tasks()):
            return
        self.o.create_task(actor="orchestrator", title=f"Fix failing tests on integration ({department})"[:160],
                           department=department, stage="maintenance", risk="medium", complexity=3, priority=1,
                           description=("These tests fail on the integration branch (not caused by any single open task)."
                                        " Find the root cause and fix it; do not delete or skip tests to make them pass."
                                        f"\nCommand: {cmd}\nFailing:\n" + "\n".join(f"- {f}" for f in sorted(failures)[:40])),
                           acceptance=["The department test command passes on integration",
                                       "No test was deleted, skipped or weakened to get there"])

    def _gate_dept(self, role: str, task: Task):
        if role == "supervisor":
            d = self.o.registry.dept("merger-integration") if "merger-integration" in self.o.registry.departments \
                else self.o.registry.dept("project-management")
            if d.id == task.department:
                d = self.o.registry.dept(ALTERNATES[role])
            return d
        d = self.o.registry.gate_department(role)
        if d.id == task.department:
            d = self.o.registry.dept(ALTERNATES[role])
        return d

    def _agent_gate(self, role: str, task: Task, wt: Path, attempt: int, tail: str, schema: dict,
                    purpose: str) -> GateOutcome:
        d = self._gate_dept("qa" if role == "qa_review" else role, task)
        agent = self.o.registry.pick_agent(d.id, None, f"{task.title} {task.description} {task.department}")
        if role == "supervisor":
            agent = d.lead
        if role == "review":
            agent = d.lead if d.gate_role == "review" else agent
        base = self.o.git.integration
        files = self.o.git.branch_diff_paths(self.o.git.run("rev-parse", "HEAD", cwd=wt))
        det = [g for g in self.o.store.gate_records(task.id, attempt) if g["gate"] == "dept_tests"]
        evidence = ("\n\n## Deterministic checks run by the orchestrator (trusted evidence: Docker/runtime checks you "
                    "cannot run yourself are executed here)\n" + "\n".join(f"{g['decision']}: {g['notes'][-2500:]}" for g in det)) if det else ""
        prompt = (self.o.ctx.build(task, wt, d.write) + "\n\n## Owner's handoff summary\n" +
                  str(task.result.get("summary", ""))[:1500] + evidence + "\n" +
                  prompts.render(tail, self.o.layout, task_id=task.id, files=", ".join(files[:80]) or "(none)", base=base))
        res = self.o.call_agent(task, agent, d, purpose, prompt, schema, wt, tools=d.tools)
        changed = self.o.git.changed_paths(wt)
        bad = self.o.perm.violations(d.id, changed)
        if bad:   # gate agents must never touch the implementation
            self.o.git.revert_paths(wt, bad)
            self.o.store.event("permission_violation", task.id, agent.id, paths=bad, gate=role)
        self.o.git.commit_all(wt, f"{task.id}: {role} gate ({agent.title})", agent.title)
        if not res.ok:
            return GateOutcome(role, "ERROR", agent.id, res.error or "gate agent failed", [])
        out = res.output
        issues = out.get("issues", []) or []
        decision = out.get("decision", "FAIL")
        if role in ("qa", "qa_review"):
            if any(i.get("severity") in ("P0", "P1") for i in issues):
                decision = "FAIL" if role == "qa" else "REJECTED"     # release-gate rule: no unresolved P0/P1
            for i in issues:
                did = self.o.store.add_defect(task.id, task.department, i, attempt)
                if i.get("severity") in ("P0", "P1", "P2"):
                    self.o.prs.ticket("defect", f"[{i.get('severity')}] {i.get('title', '')}"[:200],
                                      f"Task `{task.id}` ({task.title})\n\n{i.get('detail', '')}\n\n**Steps:** {i.get('steps', '')}\n"
                                      f"**Expected:** {i.get('expected', '')}\n**Actual:** {i.get('actual', '')}\n"
                                      f"**Evidence:** {i.get('evidence', '')}", task.department, agent.id,
                                      i.get("severity"), ref=did)
        if role == "security" and any(i.get("severity") in ("P0", "P1") for i in issues):
            decision = "REJECTED"
        return GateOutcome(role, decision, agent.id, out.get("summary", "")[:3000], issues)

    def gate_qa(self, task, wt, attempt):
        return self._agent_gate("qa", task, wt, attempt, prompts.QA_TAIL, schemas.QA_GATE, "gate_qa")

    def gate_qa_review(self, task, wt, attempt):
        """One independent call doing QA + code review (medium risk): same rigor, ~1 agent call fewer per task."""
        out = self._agent_gate("qa_review", task, wt, attempt, prompts.QA_REVIEW_TAIL, schemas.REVIEW_GATE, "gate_qa_review")
        return out

    def gate_supervisor(self, task, wt, attempt):
        recs = self.o.store.gate_records(task.id, attempt)
        txt = "\n".join(f"- {r['gate']}: {r['decision']} by {self.o.registry.display(r['reviewer'])}: {(r['notes'] or '')[:300]}"
                        for r in recs)
        tail = prompts.SUPERVISOR_TAIL.replace("{gates}", txt.replace("{", "{{").replace("}", "}}"))
        return self._agent_gate("supervisor", task, wt, attempt, tail, schemas.SUPERVISOR, "gate_supervisor")

    def gate_review(self, task, wt, attempt):
        return self._agent_gate("review", task, wt, attempt, prompts.REVIEW_TAIL, schemas.REVIEW_GATE, "gate_review")

    def gate_security(self, task, wt, attempt):
        return self._agent_gate("security", task, wt, attempt, prompts.SECURITY_TAIL, schemas.REVIEW_GATE, "gate_security")

    def gate_ci(self, task, wt, attempt):
        """GitHub Actions on the pushed task branch (independent of the orchestrator). Failures go back to the owner."""
        sha = self.o.git.sha("HEAD", cwd=wt)
        self.o.push_branch(task.branch)
        timeout = float(self.o.policy.get("github", {}).get("ci_timeout_min", 20)) * 60
        decision, details = self.o.prs.ci_status(sha, timeout)
        if decision == "FAIL":
            # Not the task's fault if the same checks already fail on integration (e.g. breakage from other work).
            base_sha = self.o.git.sha(self.o.git.int_ref)
            base_decision, base_details = self.o.prs.ci_status(base_sha, 60, poll_sec=10)
            failing = lambda txt: {l.split(":")[0].strip() for l in txt.splitlines() if ": failure" in l}  # noqa: E731
            if base_decision == "FAIL" and failing(details) and failing(details) <= failing(base_details):
                self.o.store.event("ci_preexisting_failure", task.id, "github-actions", checks=sorted(failing(details)))
                return GateOutcome("ci", "SKIPPED", "github-actions",
                                   "same checks already fail on integration (pre-existing, not caused by this task):\n"
                                   + details[-1500:], [])
        if decision == "FAIL":
            routed = self.route_foreign_failures(task, details, "CI")
            if routed:
                return GateOutcome("ci", "WAITING", "github-actions",
                                   f"CI fails only in files other departments own; fix tasks {routed} created and this "
                                   f"task waits for them.\n{details[-1500:]}", [], waits_for=routed)
        issues = [] if decision != "FAIL" else [{"severity": "P1", "title": "CI checks failed on the task branch",
                                                  "detail": details[-3000:]}]
        return GateOutcome("ci", decision, "github-actions", details[-3000:], issues)

    def route_foreign_failures(self, task: Task, log: str, source: str) -> list[str]:
        """If a failure log only names files the task's department cannot write, open one fix task per owning
        department and return their ids (the caller makes the task wait). Returns [] when the task could fix it."""
        import re as _re
        repo_files = set(self.o.git.run("ls-tree", "-r", "--name-only", self.o.git.int_ref, check=False).splitlines())
        found = set()
        for m in _re.finditer(r"([A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+\.[A-Za-z0-9]+)", log):
            cand = m.group(1).lstrip("./").removeprefix("a/").removeprefix("b/")
            if cand in repo_files:
                found.add(cand)
            else:   # tool output relative to a sub-folder (e.g. ruff in app/backend): unique suffix match
                hits = [f for f in repo_files if f.endswith("/" + cand)]
                if len(hits) == 1:
                    found.add(hits[0])
        found = {f for f in found if not f.startswith(".github/")}
        if not found or any(self.o.perm.can_write(task.department, f) for f in found):
            return []
        by: dict[str, list[str]] = {}
        for f in sorted(found):
            owners = self.o.perm.owner_of(f) or ([self.o.perm.default_owner] if self.o.perm.default_owner else [])
            if owners:
                by.setdefault(owners[0], []).append(f)
        ids = []
        for dept, files in by.items():
            title = f"Fix {source} failures in {dept} files blocking {task.id}"[:160]
            existing = next((t for t in self.o.store.tasks(department=dept) if t.title == title
                             and t.status not in ("completed", "cancelled", "failed")), None)
            t = existing or self.o.create_task(
                actor="orchestrator", title=title, department=dept, stage="maintenance", risk="medium", complexity=2,
                priority=max(0, task.priority - 5), milestone=task.milestone,
                description=(f"{source} for task {task.id} ({task.title}) fails in files your department owns. Fix the root "
                             f"cause; do not weaken checks.\nFiles: {', '.join(files)}\nLog excerpt:\n{log[-2500:]}"),
                acceptance=[f"The {source} check passes for these files", "No check was disabled or weakened"],
                result={"paths": files})
            if t:
                ids.append(t.id)
        return ids

    def gate_human(self, task, wt, attempt):
        subject = f"{task.id}#{attempt}"
        if self.o.store.approved("gate", subject) or self.o.preauthorized(task):
            if not self.o.store.approved("gate", subject):
                aid = self.o.store.request_approval("gate", subject, f"{task.title} (pre-authorized)")
                self.o.store.decide_approval(aid, True, "human:pre-authorized", "pre-authorized for this kind")
            return GateOutcome("human", "APPROVED", f"human:{self.o.human['name']}", "human approval recorded", [])
        summ = str(task.result.get("summary", ""))[:300]
        self.o.store.request_approval("gate", subject, f"[{task.department}] {task.title} — risk "
                                      f"{task.result.get('effective_risk', task.risk)}. {summ}")
        return GateOutcome("human", "PENDING", f"human:{self.o.human['name']}", "awaiting human review", [])

    # -- integration guard -------------------------------------------------------
    def verify_for_integration(self, task: Task, wt: Path, attempt: int, risk: str) -> None:
        from ..core.errors import GateBypassError
        records = self.o.store.gate_records(task.id, attempt)
        passed = {r["gate"] for r in records if r["decision"] in PASS_DECISIONS}
        missing = [g for g in self.required(risk) if g not in passed]
        if missing and self.o.store.approved("override", task.id):
            # the human is the supreme authority: an explicit, audited override stands in for missing gates
            self.o.store.record_gate(task.id, attempt, "override", f"human:{self.o.human['name']}", "APPROVED",
                                     self.o.git.sha("HEAD", cwd=wt), f"human override of: {', '.join(missing)}")
            missing = []
        if missing:
            raise GateBypassError(f"{task.id}: gates not passed: {missing}")
        work_sha = task.result.get("work_sha")
        if not work_sha:
            raise GateBypassError(f"{task.id}: no recorded work commit")
        after = self.o.git.run("diff", "--name-only", f"{work_sha}..HEAD", "--", cwd=wt).splitlines()
        gate_globs = []
        for role in ("qa", "review", "security", "supervisor"):
            gate_globs += self._gate_dept(role, task).write
        # changes that only bring the branch level with integration (merged in after gating) are not tampering:
        # only paths where HEAD still differs from integration can carry post-gate implementation changes
        # only the branch's OWN commits after gating count (not integration commits merged in to catch up)
        own = set(self.o.git.run("log", "--no-merges", "--format=", "--name-only", f"{work_sha}..HEAD",
                                 "--not", self.o.git.int_ref, cwd=wt).splitlines())
        tampered = [p for p in after if p and p in own and not matches(p, gate_globs)]
        if tampered:
            raise GateBypassError(f"{task.id}: implementation changed after gating: {tampered}")


def failure_excerpts(output: str, tests: list[str], max_lines: int = 25) -> str:
    """The pytest failure block (source location + E assertion lines) for each named test."""
    lines, out = output.splitlines(), []
    for tid in tests:
        name = tid.split("::")[-1]
        start = next((i for i, l in enumerate(lines) if re.match(r"^_{3,} .*" + re.escape(name), l)), None)
        if start is None:
            continue
        block = []
        for l in lines[start + 1:]:
            if re.match(r"^(_{3,} |={3,} )", l):
                break
            if l.startswith("E ") or (re.match(r"^\S+\.py:\d+:", l) and "/lib/python" not in l and "site-packages" not in l):
                block.append(l)
        if block:
            out.append(f"--- {tid}\n" + "\n".join(block[-max_lines:]))
    return "\n".join(out)


_BASELINE_LOCKS: dict[str, threading.Lock] = {}
_BASELINE_LOCKS_GUARD = threading.Lock()

INFRA_MARKERS = ("Connection reset by peer", "the database system is starting up", "the database system is shutting down",
                 "No such container", "port is already allocated", "Cannot connect to the Docker daemon",
                 "Conflict. The container name", "connection to server at \"127.0.0.1\"", "Connect call failed ('127.0.0.1'")


def infra_flake(output: str) -> bool:
    """Failures caused by the check's own throwaway containers (startup races, cleanup), not by the code under test."""
    return any(m in output for m in INFRA_MARKERS)
