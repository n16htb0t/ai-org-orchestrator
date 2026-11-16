"""Quality gate pipeline. Gates are run by departments independent of the owner; decisions are persisted with the
commit they evaluated. Integration refuses work whose required gates did not all pass for the current attempt."""
from __future__ import annotations

import re
import subprocess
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
ALTERNATES = {"qa": "merger-integration", "review": "architecture", "security": "reviewer"}


@dataclass
class GateOutcome:
    gate: str
    decision: str
    reviewer: str
    notes: str
    issues: list[dict]

    @property
    def passed(self) -> bool:
        return self.decision in PASS_DECISIONS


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
        return gates

    # -- run -------------------------------------------------------------------
    def run(self, task: Task, wt: Path, risk: str, attempt: int) -> list[GateOutcome]:
        outcomes = []
        for gate in self.required(risk):
            fn = getattr(self, f"gate_{gate}")
            out = fn(task, wt, attempt)
            sha = self.o.git.sha("HEAD", cwd=wt)
            self.o.store.record_gate(task.id, attempt, gate, out.reviewer, out.decision, sha, out.notes)
            outcomes.append(out)
            if not out.passed:
                break
        return outcomes

    def gate_dept_tests(self, task: Task, wt: Path, attempt: int) -> GateOutcome:
        src = self.o.policy["project"]["source_root"]
        cmds = [c for c in self.o.policy.get("dept_tests", []) if c["department"] == task.department]
        if not cmds:
            return GateOutcome("dept_tests", "SKIPPED", "orchestrator", "no test command configured for department", [])
        notes = []
        for c in cmds:
            when = c.get("when", "").replace("{src}", src)
            if when and not (wt / when).exists():
                notes.append(f"skipped ({when} absent)")
                continue
            cmd = c["command"].replace("{src}", src)
            try:
                p = subprocess.run(cmd, shell=True, cwd=wt, capture_output=True, text=True, timeout=1200)
            except subprocess.TimeoutExpired:
                return GateOutcome("dept_tests", "FAIL", "orchestrator", f"timeout: {cmd}", [])
            # progress/noise goes to stderr; keep results (stdout) last so they survive truncation
            tail = (p.stderr[-1200:] + "\n--- stdout ---\n" + p.stdout[-2400:]) if p.returncode == 0 else (p.stdout + p.stderr)[-2500:]
            if p.returncode != 0:
                return GateOutcome("dept_tests", "FAIL", "orchestrator", f"$ {cmd}\nexit {p.returncode}\n{tail}",
                                   [{"severity": "P1", "title": "Department test suite fails", "detail": tail,
                                     "steps": cmd, "expected": "exit 0", "actual": f"exit {p.returncode}"}])
            notes.append(f"$ {cmd} -> ok\n{tail[-2400:]}")
        return GateOutcome("dept_tests", "PASS" if any("-> ok" in n for n in notes) else "SKIPPED", "orchestrator",
                           "\n".join(notes), [])

    def _gate_dept(self, role: str, task: Task):
        d = self.o.registry.gate_department(role)
        if d.id == task.department:
            d = self.o.registry.dept(ALTERNATES[role])
        return d

    def _agent_gate(self, role: str, task: Task, wt: Path, attempt: int, tail: str, schema: dict,
                    purpose: str) -> GateOutcome:
        d = self._gate_dept(role, task)
        agent = self.o.registry.pick_agent(d.id, None, f"{task.title} {task.description} {task.department}")
        if role == "review":
            agent = d.lead if d.gate_role == "review" else agent
        base = self.o.git.integration
        files = self.o.git.branch_diff_paths(self.o.git.run("rev-parse", "HEAD", cwd=wt))
        det = [g for g in self.o.store.gate_records(task.id, attempt) if g["gate"] == "dept_tests"]
        evidence = ("\n\n## Deterministic checks run by the orchestrator (trusted evidence: Docker/runtime checks you "
                    "cannot run yourself are executed here)\n" + "\n".join(f"{g['decision']}: {g['notes'][-2500:]}" for g in det)) if det else ""
        prompt = (self.o.ctx.build(task, wt, d.write) + "\n\n## Owner's handoff summary\n" +
                  str(task.result.get("summary", ""))[:1500] + evidence + "\n" +
                  tail.format(task_id=task.id, files=", ".join(files[:80]) or "(none)", base=base))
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
        if role == "qa":
            if any(i.get("severity") in ("P0", "P1") for i in issues):
                decision = "FAIL"          # release-gate rule: no unresolved P0/P1
            for i in issues:
                self.o.store.add_defect(task.id, task.department, i, attempt)
        if role == "security" and any(i.get("severity") in ("P0", "P1") for i in issues):
            decision = "REJECTED"
        return GateOutcome(role, decision, agent.id, out.get("summary", "")[:3000], issues)

    def gate_qa(self, task, wt, attempt):
        return self._agent_gate("qa", task, wt, attempt, prompts.QA_TAIL, schemas.QA_GATE, "gate_qa")

    def gate_review(self, task, wt, attempt):
        return self._agent_gate("review", task, wt, attempt, prompts.REVIEW_TAIL, schemas.REVIEW_GATE, "gate_review")

    def gate_security(self, task, wt, attempt):
        return self._agent_gate("security", task, wt, attempt, prompts.SECURITY_TAIL, schemas.REVIEW_GATE, "gate_security")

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
        if missing:
            raise GateBypassError(f"{task.id}: gates not passed: {missing}")
        work_sha = task.result.get("work_sha")
        if not work_sha:
            raise GateBypassError(f"{task.id}: no recorded work commit")
        after = self.o.git.run("diff", "--name-only", f"{work_sha}..HEAD", "--", cwd=wt).splitlines()
        gate_globs = []
        for role in ("qa", "review", "security"):
            gate_globs += self._gate_dept(role, task).write
        tampered = [p for p in after if p and not matches(p, gate_globs)]
        if tampered:
            raise GateBypassError(f"{task.id}: implementation changed after gating: {tampered}")
