"""Central orchestration engine: scheduling, delegation, execution, gates, integration, recovery."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import time
import tomllib
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

from ..agents import prompts, schemas
from ..communication.board import Board
from ..context.context import ContextBuilder
from ..core.errors import BudgetExceeded, GateBypassError, SelfApprovalError
from ..core.models import STAGES, TERMINAL, AgentResult, Task, new_id
from ..gitops.git import Git, GitError
from ..permissions.permissions import PermissionManager
from ..providers.base import AgentCall, Provider, get_provider
from ..registry.registry import Agent, Department, Registry
from ..routing.router import ModelRouter
from ..state.store import Store
from ..workflow.gates import GatePipeline

PKG = Path(__file__).resolve().parent.parent


def load_policy(repo: Path) -> dict:
    p = repo / "orchestration" / "policy.toml"
    return tomllib.loads((p if p.exists() else PKG / "config" / "policy.toml").read_text())


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


class Orchestrator:
    def __init__(self, repo: str | Path, provider: Provider | None = None, policy: dict | None = None):
        self.repo = Path(repo).resolve()
        self.policy = policy or load_policy(self.repo)
        proj = self.policy["project"]
        reg_path = self.repo / "orchestration" / "departments.toml"
        self.store = Store(self.repo / ".orch" / "state.db")
        # Names are assigned once and persisted, so adding departments never renames existing agents.
        known = json.loads(self.store.kv_get("agent_names") or "{}")
        self.registry = Registry.load(reg_path if reg_path.exists() else None, src=proj["source_root"], names=known)
        names = {a.id: a.name for a in self.registry.agents.values()}
        if names != known:
            self.store.kv_set("agent_names", json.dumps({**known, **names}))
        self.git = Git(self.repo, proj["main_branch"], proj["integration_branch"])
        self.perm = PermissionManager(self.registry)
        self.router = ModelRouter(self.policy)
        self.ctx = ContextBuilder(self.store, self.policy)
        self.gates = GatePipeline(self)
        self.board = Board(self)
        self.provider = provider or get_provider(self.policy["routing"]["provider"])
        self.ex = self.policy["execution"]
        self.project_name = self.store.kv_get("project_name") or self.repo.name
        self.preauth: set[str] = set(json.loads(self.store.kv_get("preauth") or "[]"))
        h = self.policy.get("human", {})
        self.human = {"name": h.get("name", "You"), "handle": h.get("handle", ""),
                      "title": h.get("title", "Project Owner & Main Reviewer"),
                      "review_level": h.get("review_level", "critical"),
                      "milestone_signoff": bool(h.get("milestone_signoff", True))}
        self.log = lambda msg: print(f"[orch {time.strftime('%H:%M:%S')}] {msg}", flush=True)
        self.merge_lock = threading.Lock()     # integration queue (long: merge + integration tests)
        self._reserve_lock = threading.Lock()
        self.reserved: dict[str, float] = {}   # in-flight spend estimates per department
        sb = self.policy.get("sandbox", {})
        self.sandbox_rw: list[str] | None = (list(sb.get("rw", [])) if sb.get("enabled", True) and shutil.which("bwrap")
                                             else None)

    # ------------------------------------------------------------------ helpers
    def preauthorized(self, task: Task) -> bool:
        return task.kind in self.preauth

    def set_preauth(self, kinds: set[str]) -> None:
        self.preauth = kinds
        self.store.kv_set("preauth", json.dumps(sorted(kinds)))
        self.store.event("preauthorization", None, "human", kinds=sorted(kinds))

    def dept_budget(self, d: Department) -> float:
        raises = len(self.store.q("SELECT 1 FROM approvals WHERE kind='budget' AND subject=? AND status='approved'", (d.id,)))
        return d.budget_usd * (1 + raises)

    def total_budget(self) -> float:
        raises = len(self.store.q("SELECT 1 FROM approvals WHERE kind='budget' AND subject='total' AND status='approved'"))
        return float(self.policy["budgets"]["total_usd"]) * (1 + raises)

    def check_budget(self, d: Department, estimate: float = 0.0) -> None:
        """Spend + in-flight reservations must stay under budget, so parallel calls cannot jointly overshoot."""
        with self._reserve_lock:
            pending_all = sum(self.reserved.values())
            pending = self.reserved.get(d.id, 0.0)
            if self.store.spend() + pending_all + estimate > self.total_budget():
                self.store.request_approval("budget", "total", f"organization spend ${self.store.spend():.2f}")
                raise BudgetExceeded("organization budget exhausted")
            if self.store.spend(d.id) + pending + estimate > self.dept_budget(d):
                self.store.request_approval("budget", d.id, f"{d.name} spend ${self.store.spend(d.id):.2f}")
                raise BudgetExceeded(f"{d.id} budget exhausted")
            self.reserved[d.id] = pending + estimate

    def release_budget(self, d: Department, estimate: float) -> None:
        with self._reserve_lock:
            self.reserved[d.id] = max(0.0, self.reserved.get(d.id, 0.0) - estimate)

    # ------------------------------------------------------------- agent calls
    def call_agent(self, task: Task, agent: Agent, dept: Department, purpose: str, prompt: str, schema: dict,
                   cwd: Path, tools: list[str] | None = None) -> AgentResult:
        if purpose.startswith("gate_") and dept.id == task.department:
            raise SelfApprovalError(f"{dept.id} cannot gate its own task {task.id}")
        route_key = purpose if purpose != "work" else None
        if purpose == "gate_review" and task.result.get("effective_risk", task.risk) in ("high", "critical"):
            route_key = "gate_review_high"     # deep review only where risk warrants it
        route = self.router.route(dept.tier, task.kind, task.complexity, route_key)
        estimate = float(self.policy["budgets"].get("estimate_usd", {}).get(route.tier, 0.0))
        self.check_budget(dept, estimate)
        try:
            return self._call(task, agent, dept, purpose, prompt, schema, cwd, tools, route)
        finally:
            self.release_budget(dept, estimate)

    def _call(self, task: Task, agent: Agent, dept: Department, purpose: str, prompt: str, schema: dict,
              cwd: Path, tools: list[str] | None, route) -> AgentResult:
        n = len(self.store.q("SELECT 1 FROM runs WHERE task_id=?", (task.id,))) + 1
        log_path = self.repo / ".orch" / "logs" / task.id / f"{n:02d}-{purpose}-{agent.id}.jsonl"
        call = AgentCall(agent_id=agent.id, department=dept.id,
                         system_prompt=prompts.system_prompt(agent, dept, self.project_name), prompt=prompt, cwd=cwd,
                         model=route.model, fallback_model=route.fallback, schema=schema, tools=tools or dept.tools,
                         bash_allow=self.policy.get("agent_bash_allow", {}).get("commands", []) + dept.bash_extra,
                         budget_usd=route.budget_usd, timeout_sec=int(self.ex["agent_timeout_sec"]),
                         purpose=purpose, task_id=task.id, log_path=log_path, sandbox_rw=self.sandbox_rw)
        ctx_docs = prompt.count("\n### ")
        retries = int(self.ex["transient_retries"])
        res: AgentResult | None = None
        for i in range(retries + 2):
            self.log(f"{task.id} {purpose:<13} {agent.display} ({call.model})")
            run_id = self.store.start_run(task.id, agent.id, dept.id, purpose, call.model, str(log_path), len(call.prompt))
            res = self.provider.run(call)
            self.store.end_run(run_id, res.ok, res.error)
            self.store.record_usage(task.id, agent.id, dept.id, purpose, res, len(call.prompt), ctx_docs)
            if res.ok:
                return res
            self.store.event("agent_failure", task.id, agent.id, purpose=purpose, error=res.error,
                             error_class=res.error_class, attempt=i + 1)
            if res.error_class == "transient" and i < retries:
                time.sleep(float(self.ex["backoff_base_sec"]) * (2 ** i))
                continue
            if res.error_class in ("transient", "timeout") and i >= retries:
                alt = self.router.downgrade(route)       # alternative model routing
                if alt and i == retries:
                    call.model, call.fallback_model, call.budget_usd = alt.model, None, alt.budget_usd
                    self.store.event("model_reroute", task.id, agent.id, model=alt.model)
                    continue
            if res.error_class == "invalid_output" and i == 0:
                call.prompt = prompt + "\n\nIMPORTANT: you must finish by returning the structured JSON result."
                continue
            break
        return res  # type: ignore[return-value]

    # ------------------------------------------------------------------ tasks
    def create_task(self, actor: str = "orchestrator", **kw: Any) -> Task | None:
        """Create a task with duplicate detection (same normalized title + department + milestone)."""
        title, dept = kw["title"], kw["department"]
        self.registry.dept(dept)
        for t in self.store.tasks(department=dept):
            if norm(t.title) == norm(title) and t.milestone == kw.get("milestone") and t.status != "cancelled":
                self.store.event("duplicate_skipped", t.id, actor, title=title)
                return None
        if not kw.get("complexity"):
            kw["complexity"] = self.router.assess_complexity(title, kw.get("description", ""), kw.get("acceptance", []))
        task = Task(id=kw.pop("id", None) or new_id("T"), **kw)
        if task.stage not in STAGES:
            task.stage = "development"
        return self.store.add_task(task, actor)

    def ready(self) -> list[Task]:
        out = []
        for t in self.store.tasks():
            if t.status not in ("backlog", "assigned") or t.kind == "plan":
                continue
            deps = [self.store.get_task(d) for d in t.depends_on]
            if any(d is None or d.status in ("failed", "cancelled") for d in deps):
                self.store.set_status(t, "blocked", reason="dependency failed")
                self.store.add_message("orchestrator", "project-management", "escalation", t.id,
                                       {"reason": "dependency failed or missing", "deps": t.depends_on})
                continue
            if all(d.status == "completed" for d in deps):  # type: ignore[union-attr]
                out.append(t)
        return out

    def recover(self) -> None:
        """Resume after crash/restart: in-flight work returns to the queue; branches keep the work."""
        for t in self.store.tasks():
            if t.status == "review" and t.result.get("work_sha") and t.branch:
                t.result["resume_gates"] = True    # work is committed: re-run gates only, don't redo the work
                self.store.save_task(t)
                self.store.set_status(t, "assigned", reason="recovered after restart (resuming gates)")
            elif t.status in ("in_progress", "review"):
                self.store.set_status(t, "assigned", reason="recovered after restart")
        for r in self.store.q("SELECT id FROM runs WHERE status='running'"):
            self.store.end_run(r["id"], False, "interrupted by restart")
        self.kill_orphan_agents()

    def kill_orphan_agents(self) -> None:
        """Agents left over from a crashed orchestrator would keep editing worktrees we are about to reuse."""
        import os
        import signal
        root = str(self.git.wt_root)
        for pid in filter(str.isdigit, os.listdir("/proc") if os.path.isdir("/proc") else []):
            try:
                cwd = os.readlink(f"/proc/{pid}/cwd")
                cmd = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
            except OSError:
                continue
            if cwd.startswith(root) and any(c.endswith(b"claude") for c in cmd[:1]) and int(pid) != os.getpid():
                try:
                    os.kill(int(pid), signal.SIGKILL)
                    self.store.event("orphan_agent_killed", None, "orchestrator", pid=int(pid), cwd=cwd)
                except OSError:
                    pass

    def _reject(self, task: Task, reason: str, feedback: str) -> None:
        task.feedback.append(feedback[:3000])
        self.store.event("rejected", task.id, "orchestrator", reason=reason)
        if task.attempts >= int(self.ex["max_attempts"]):
            self.store.set_status(task, "failed", reason=f"attempts exhausted: {reason}")
            self.store.add_message("orchestrator", "project-management", "escalation", task.id,
                                   {"reason": reason, "feedback": feedback[:1500]})
        else:
            self.store.set_status(task, "rejected", reason=reason)
            self.store.set_status(task, "assigned", reason="returned to owning department")

    def _spawn_requests(self, task: Task, requests: list[dict], blocking_only: bool = False) -> list[str]:
        ids = []
        for r in requests[:4]:
            if blocking_only and not r.get("blocking", True):
                continue
            to = r.get("to_department", "")
            if to not in self.registry.departments or to == task.department:
                continue
            if task.depth >= int(self.ex["max_delegation_depth"]) + 1:
                continue
            t = self.create_task(actor=task.department, title=r["title"][:160], department=to,
                                 description=f"Requested by {task.department} for {task.id}.\n{r.get('description', '')}",
                                 milestone=task.milestone, stage=task.stage, risk="medium",
                                 acceptance=[f"Satisfies the request from {task.department}: {r['title'][:120]}"],
                                 depth=task.depth + 1, priority=max(0, task.priority - 5))
            if t:
                ids.append(t.id)
                self.store.add_message(task.department, to, "change_request", task.id, r)
        return ids

    # ---------------------------------------------------------------- execution
    def execute(self, task: Task) -> None:
        try:
            if task.kind == "work" and task.complexity >= int(self.ex["decompose_complexity_threshold"]) \
                    and task.depth < int(self.ex["max_delegation_depth"]) and not task.result.get("decomposed"):
                if self.decompose(task):
                    return
            self.execute_work(task)
        except BudgetExceeded as e:
            self.store.set_status(task, "blocked", reason=str(e))
        except (GitError, GateBypassError, SelfApprovalError) as e:
            self.store.event("error", task.id, "orchestrator", error=str(e))
            self._reject(task, "orchestration error", str(e))
        except Exception as e:  # never lose a task to an unexpected crash
            self.store.event("crash", task.id, "orchestrator", error=repr(e))
            self._reject(task, "unexpected error", repr(e))
        finally:
            if self.merge_lock.acquire(blocking=False):   # never stall a worker behind a long integration run
                try:
                    self.board.sync()
                except Exception as e:
                    self.store.event("board_sync_error", task.id, error=repr(e))
                finally:
                    self.merge_lock.release()

    def decompose(self, task: Task) -> bool:
        d = self.registry.dept(task.department)
        self.store.set_status(task, "in_progress", phase="decompose")
        wt = self.git.worktree(f"{task.id}-plan", f"orch/read/{task.id}")
        self.git.run("reset", "-q", "--hard", self.git.int_ref, "--", cwd=wt)
        roster = ", ".join(f"{a.id} ({a.title})" for a in d.specialists)
        prompt = self.ctx.build(task, wt, []) + prompts.DECOMPOSE_TAIL.format(
            max_sub=self.ex["max_subtasks_per_decomposition"], roster=roster)
        res = self.call_agent(task, d.lead, d, "decompose", prompt, schemas.DECOMPOSE, wt,
                              tools=["Read", "Glob", "Grep"])
        self.git.remove_worktree(f"{task.id}-plan")
        task.result["decomposed"] = True
        if not res.ok:
            self.store.event("decompose_failed", task.id, d.lead.id, error=res.error)
            self.store.set_status(task, "assigned", reason="decomposition failed; executing directly")
            return False
        subs = (res.output.get("subtasks") or [])[: int(self.ex["max_subtasks_per_decomposition"])]
        self._spawn_requests(task, res.output.get("requests") or [])
        if len(subs) <= 1:
            if subs:
                task.agent = subs[0].get("agent") or task.agent
                task.acceptance = list(dict.fromkeys(task.acceptance + subs[0].get("acceptance", [])))
            self.store.save_task(task)
            self.store.set_status(task, "assigned", reason="decomposition: single unit, executing directly")
            return False
        ref_to_id: dict[str, str] = {}
        created: list[tuple[Task, list[str]]] = []
        for s in subs:
            agent = self.registry.pick_agent(d.id, s.get("agent"), s["title"])
            t = Task(id=new_id("T"), title=s["title"][:160], department=d.id, description=s.get("description", ""),
                     agent=agent.id, parent_id=task.id, milestone=task.milestone, stage=task.stage,
                     priority=task.priority, risk=task.risk, complexity=int(s.get("complexity") or 2),
                     acceptance=s.get("acceptance", []), requirements=task.requirements,
                     depends_on=list(task.depends_on), depth=task.depth + 1)
            ref_to_id[s["ref"]] = t.id
            created.append((t, s.get("depends_on") or []))
        for t, refs in created:
            t.depends_on += [ref_to_id[r] for r in refs if r in ref_to_id and ref_to_id[r] != t.id]
            self.store.add_task(t, d.lead.id)
        task.result["summary"] = res.output.get("summary", "")[:1500]
        task.result["children"] = [t.id for t, _ in created]
        self.store.save_task(task)
        self.store.set_status(task, "delegated", children=len(created))
        return True

    def execute_work(self, task: Task) -> None:
        d = self.registry.dept(task.department)
        if task.result.pop("resume_gates", False):
            wt = self.git.worktree(task.id, task.branch)
            # discard uncommitted leftovers from the interrupted gate; committed work stays
            self.git.run("reset", "-q", "--hard", "HEAD", cwd=wt)
            self.git.run("clean", "-qfd", cwd=wt)
            self.store.save_task(task)
            self.store.set_status(task, "review", attempt=task.attempts, reason="resuming gates")
            self.run_gates_and_integrate(task, wt, task.attempts)
            return
        task.attempts += 1
        attempt = task.attempts
        task.branch = task.branch or f"dept/{task.department}/{task.id}"
        self.store.set_status(task, "in_progress", attempt=attempt)
        wt = self.git.worktree(task.id, task.branch)
        ok, conflict = self.git.sync_with_integration(wt)
        if not ok:   # stale branch conflicts with integrated work: restart from integration with feedback
            self.git.run("reset", "-q", "--hard", self.git.int_ref, "--", cwd=wt)
            task.feedback.append(f"Your previous branch conflicted with integrated work in: {conflict}. "
                                 "It was reset to the latest integration; redo the change on top of it.")
        agent = self.registry.pick_agent(d.id, task.agent, f"{task.title} {task.description}")
        task.agent = agent.id
        if task.kind == "scout":
            existing = "; ".join(p["title"] for p in self.store.q("SELECT title FROM proposals ORDER BY ts DESC LIMIT 60")) or "none"
            tail = prompts.SCOUT_TAIL.format(max_props=self.policy.get("scout", {}).get("max_proposals", 8), existing=existing)
        else:
            tail = prompts.DISCOVERY_TAIL if task.kind == "discovery" else prompts.WORK_TAIL
        prompt = self.ctx.build(task, wt, d.write) + "\n" + tail
        res = self.call_agent(task, agent, d, "work", prompt, schemas.WORK, wt)
        if not res.ok:
            self._reject(task, f"agent failure ({res.error_class})", f"Previous attempt failed: {res.error}")
            return
        out = res.output
        changed = self.git.changed_paths(wt)
        bad = self.perm.violations(d.id, changed)
        if bad:
            self.git.revert_paths(wt, bad)
            self.store.event("permission_violation", task.id, agent.id, paths=bad)
            self._reject(task, "permission violation",
                         f"You modified files outside your department's workspace (reverted): {bad}. "
                         "Request such changes from the owning department via `requests` instead.")
            return
        for p in out.get("proposals") or []:
            self.store.add_proposal(d.id, task.id, p)
        if out.get("status") == "blocked":
            dep_ids = self._spawn_requests(task, out.get("requests") or [], blocking_only=True)
            task.result["blockers"] = out.get("blockers", [])
            task.attempts -= 1  # being blocked on others is not a failed attempt
            if dep_ids:
                task.depends_on += dep_ids
                task.feedback.append("Previously blocked on: " + "; ".join(out.get("blockers", [])[:5]) +
                                     f". Dependency tasks {dep_ids} were created and completed first.")
                self.store.save_task(task)
                self.store.set_status(task, "backlog", reason="waiting on requested work", deps=dep_ids)
            else:
                self.store.save_task(task)
                self.store.set_status(task, "blocked", reason="; ".join(out.get("blockers", []))[:500])
                self.store.add_message(d.id, "project-management", "escalation", task.id,
                                       {"blockers": out.get("blockers", [])})
            return
        self._spawn_requests(task, out.get("requests") or [])
        sha = self.git.commit_all(wt, f"{task.id}: {task.title}\n\n{out.get('summary', '')[:900]}\n\nAgent: {agent.display} ({d.name})", agent.display)
        has_work = bool(sha) or bool(self.git.branch_diff_paths(task.branch))
        if not has_work:
            self._reject(task, "no deliverable", "No file changes were produced. Deliver the actual artifacts.")
            return
        task.result.update({"summary": out.get("summary", "")[:1500], "files": changed[:200],
                            "tests_run": out.get("tests_run", []), "test_results": str(out.get("test_results", ""))[:1500],
                            "work_sha": self.git.sha("HEAD", cwd=wt)})
        self.store.save_task(task)
        self.store.set_status(task, "review", attempt=attempt)
        self.run_gates_and_integrate(task, wt, attempt)

    def run_gates_and_integrate(self, task: Task, wt: Path, attempt: int) -> None:
        changed = self.git.branch_diff_paths(task.branch)
        risk = self.gates.effective_risk(task, changed)
        task.result["effective_risk"] = risk
        outcomes = self.gates.run(task, wt, risk, attempt)
        last = outcomes[-1] if outcomes else None
        if last and last.decision == "PENDING":
            self.store.save_task(task)
            self.store.set_status(task, "blocked", reason="awaiting human approval", gate="human")
            return
        if last and not last.passed:
            issues = "\n".join(f"- [{i.get('severity')}] {i.get('title')}: {str(i.get('detail', ''))[:400]}"
                               for i in last.issues[:12])
            self._reject(task, f"{last.gate} gate {last.decision}",
                         f"{last.gate.upper()} gate ({last.reviewer}) decision {last.decision}: {last.notes[:1500]}\n{issues}")
            return
        findings = [(o.gate, i) for o in outcomes if o.decision == "APPROVED_WITH_CHANGES" for i in o.issues]
        open_defects = self.store.q("SELECT severity, title, actual FROM defects WHERE task_id=? AND status='open' AND attempt=?",
                                    (task.id, attempt))
        if (findings or open_defects) and not task.title.startswith("Follow-up:"):
            lines = [f"- [{g}] [{i.get('severity')}] {i.get('title')}: {str(i.get('detail', ''))[:300]}" for g, i in findings[:15]]
            lines += [f"- [qa defect] [{d['severity']}] {d['title']}: {str(d['actual'] or '')[:200]}" for d in open_defects[:10]]
            self.create_task(actor="orchestrator", title=f"Follow-up: {task.title}"[:160], department=task.department,
                             description="Non-blocking findings from the quality gates (review, security, QA):\n" + "\n".join(lines),
                             milestone=task.milestone, stage=task.stage, risk="low", priority=task.priority + 20,
                             acceptance=["Each listed finding is fixed, or explicitly justified in the handoff summary."],
                             requirements=task.requirements, depends_on=[task.id], depth=task.depth)
        self.integrate(task, wt, attempt, risk)

    def integrate(self, task: Task, wt: Path, attempt: int, risk: str) -> None:
        """Merger department's authorized integration path: verify gates, merge, integration tests, fast-forward."""
        self.push_branch(task.branch)   # lets the GitHub ownership check see every task branch
        with self.merge_lock:
            self.gates.verify_for_integration(task, wt, attempt, risk)
            ok, conflict = self.git.sync_with_integration(wt)
            if not ok:
                self.store.x("INSERT INTO integrations(ts,task_id,branch,result,commit_sha,notes) VALUES(?,?,?,?,?,?)",
                             (time.time(), task.id, task.branch, "conflict", None, conflict))
                self.store.add_message("merger-integration", task.department, "change_request", task.id,
                                       {"reason": "merge conflict", "files": conflict})
                self._reject(task, "merge conflict", f"Merge conflict with integration in: {conflict}")
                return
            cmd = self.policy.get("integration", {}).get("command")
            if cmd:
                cmd = cmd.replace("{src}", self.policy["project"]["source_root"])
                p = subprocess.run(cmd, shell=True, cwd=wt, capture_output=True, text=True, timeout=1800)
                if p.returncode != 0:
                    tail = (p.stdout + p.stderr)[-2000:]
                    self.store.x("INSERT INTO integrations(ts,task_id,branch,result,commit_sha,notes) VALUES(?,?,?,?,?,?)",
                                 (time.time(), task.id, task.branch, "tests_failed", None, tail))
                    self._reject(task, "integration tests failed", f"Integration test failure after merge:\n{tail}")
                    return
            sha = self.git.sha("HEAD", cwd=wt)
            self.git.ff_integration(sha)
            self.store.x("INSERT INTO integrations(ts,task_id,branch,result,commit_sha,notes) VALUES(?,?,?,?,?,?)",
                         (time.time(), task.id, task.branch, "merged", sha, ""))
        # Only defects found on EARLIER attempts are verified fixed: a later QA pass re-tested them.
        # Defects reported on the passing attempt (P2-P4) stay open and travel in the follow-up task.
        for row in self.store.q("SELECT id FROM defects WHERE task_id=? AND status='open' AND attempt<?", (task.id, attempt)):
            self.store.x("UPDATE defects SET status='fixed', verification=? WHERE id=?",
                         (f"fix verified by QA gate on attempt {attempt}", row["id"]))
        if task.kind == "discovery":
            aid = self.store.request_approval("vision", "PROJECT_VISION.md", "approved through discovery human gate")
            self.store.decide_approval(aid, True, "human-gate", f"via {task.id}")
        self.store.set_status(task, "completed", commit=sha)
        self.git.remove_worktree(task.id)
        self.push("integration")

    def push_branch(self, branch: str | None) -> None:
        if branch and self.policy.get("github", {}).get("push", True) and not subprocess.run(
                ["git", "remote", "get-url", "origin"], cwd=self.repo, capture_output=True).returncode:
            p = subprocess.run(["git", "push", "-q", "-f", "origin", f"refs/heads/{branch}:refs/heads/{branch}"],
                               cwd=self.repo, capture_output=True, text=True)
            self.store.event("push", None, "orchestrator", branches=[branch], ok=p.returncode == 0,
                             error=p.stderr[-300:] if p.returncode else None)

    def push(self, *branches: str) -> None:
        if not self.policy.get("github", {}).get("push", True):
            return
        if subprocess.run(["git", "remote", "get-url", "origin"], cwd=self.repo, capture_output=True).returncode:
            return
        p = subprocess.run(["git", "push", "-q", "origin", *branches], cwd=self.repo, capture_output=True, text=True)
        self.store.event("push", None, "orchestrator", branches=list(branches), ok=p.returncode == 0,
                         error=p.stderr[-300:] if p.returncode else None)

    def resume_approved(self) -> None:
        """Continue work unblocked by human decisions (gate approvals, budget raises)."""
        pending_budget = {r["subject"] for r in self.store.q("SELECT subject FROM approvals WHERE kind='budget' AND status='pending'")}
        for t in self.store.tasks(status="blocked"):
            last = self.store.q("SELECT data FROM events WHERE task_id=? AND type='status' ORDER BY id DESC LIMIT 1", (t.id,))
            info = json.loads(last[0]["data"]) if last else {}
            if info.get("gate") == "human":
                subject = f"{t.id}#{t.attempts}"
                rows = self.store.q("SELECT status FROM approvals WHERE kind='gate' AND subject=? ORDER BY ts DESC LIMIT 1", (subject,))
                if not rows or rows[0]["status"] == "pending":
                    continue
                if rows[0]["status"] == "rejected":
                    note = self.store.q("SELECT note FROM approvals WHERE kind='gate' AND subject=? ORDER BY ts DESC LIMIT 1",
                                        (subject,))[0]["note"] or "no reason given"
                    self._reject(t, "human requested changes",
                                 f"{self.human['name']} ({self.human['title']}) requested changes: {note}")
                    continue
                wt = self.git.worktree(t.id, t.branch)
                self.store.record_gate(t.id, t.attempts, "human", f"human:{self.human['name']}", "APPROVED",
                                       self.git.sha("HEAD", cwd=wt), "")
                self.store.set_status(t, "review", reason="human approved")
                try:
                    self.integrate(t, wt, t.attempts, t.result.get("effective_risk", "critical"))
                except (GateBypassError, GitError) as e:
                    self._reject(t, "integration refused", str(e))
            elif "budget" in str(info.get("reason", "")) and not pending_budget:
                self.store.set_status(t, "assigned", reason="budget approved")

    def close_delegated(self) -> None:
        for t in self.store.tasks(status="delegated"):
            kids = [self.store.get_task(c) for c in t.result.get("children", [])]
            if kids and all(k and k.status == "completed" for k in kids):
                t.result["summary"] = (t.result.get("summary", "") + "\nSubtasks: " +
                                       "; ".join(f"{k.title}: {k.result.get('summary', '')[:150]}" for k in kids))[:1500]
                self.store.save_task(t)
                self.store.set_status(t, "completed", reason="all subtasks completed")
            elif any(k and k.status in ("failed", "cancelled") for k in kids):
                self.store.set_status(t, "failed", reason="subtask failed")
                self.store.add_message(t.department, "project-management", "escalation", t.id, {"reason": "subtask failed"})

    # ------------------------------------------------------------------ loop
    def run(self, milestone: str | None = None, max_tasks: int | None = None) -> dict:
        self.recover()
        while True:
            self._run_loop(milestone, max_tasks)
            if not milestone or self.milestone_review(milestone) != "replanned":
                break
        with self.merge_lock:
            self.board.sync()
        return self.summary()

    def run_task(self, task_id: str) -> None:
        """Execute exactly one task (and its gates/integration) now."""
        self.recover()
        t = self.store.get_task(task_id)
        if t and t.status in ("backlog", "assigned"):
            self.execute(t)

    # ------------------------------------------------------- human review
    def milestone_state(self, m: str) -> dict:
        ts = [t for t in self.store.tasks(milestone=m) if t.kind in ("work", "discovery")]
        open_def = self.store.q("SELECT d.severity FROM defects d JOIN tasks t ON t.id=d.task_id "
                                "WHERE t.milestone=? AND d.status='open'", (m,))
        spend = self.store.q("SELECT COALESCE(SUM(u.cost_usd),0) c FROM usage u JOIN tasks t ON t.id=u.task_id "
                             "WHERE t.milestone=?", (m,))[0]["c"]
        return {"tasks": len(ts), "completed": sum(t.status == "completed" for t in ts),
                "done": bool(ts) and all(t.status in ("completed", "cancelled") for t in ts),
                "open_defects": [d["severity"] for d in open_def], "spend": spend}

    def milestone_review(self, m: str) -> str:
        """Human sign-off of a finished milestone. Returns approved | pending | replanned | open."""
        if not self.human["milestone_signoff"]:
            return "approved"
        st = self.milestone_state(m)
        if not st["done"]:
            return "open"
        rows = self.store.q("SELECT * FROM approvals WHERE kind='milestone' AND subject=? ORDER BY ts DESC", (m,))
        if rows and rows[0]["status"] == "approved":
            return "approved"
        if rows and rows[0]["status"] == "rejected" and not (rows[0]["note"] or "").startswith("[handled]"):
            note = rows[0]["note"] or "no details given"
            self.store.x("UPDATE approvals SET note=? WHERE id=?", ("[handled] " + note, rows[0]["id"]))
            self.plan([m], feedback=f"{self.human['name']} ({self.human['title']}) reviewed milestone {m} and "
                                    f"requested changes: {note}")
            return "replanned"
        detail = (f"Milestone {m} delivered: {st['completed']}/{st['tasks']} tasks, open defects "
                  f"{', '.join(st['open_defects']) or 'none'}, spend ${st['spend']:.2f}. Review integration branch, "
                  f"then approve to start the next milestone or request changes.")
        self.store.request_approval("milestone", m, detail)
        return "pending"

    def _run_loop(self, milestone: str | None, max_tasks: int | None) -> None:
        parallel = int(self.ex["max_parallel"])
        started = 0
        running: dict[Future, str] = {}
        with ThreadPoolExecutor(max_workers=parallel) as pool:
            while True:
                self.close_delegated()
                self.resume_approved()
                busy = set(running.values())
                ready = [t for t in self.ready() if t.id not in busy and (not milestone or t.milestone == milestone)]
                while ready and len(running) < parallel and (max_tasks is None or started < max_tasks):
                    t = ready.pop(0)
                    self.store.set_status(t, "assigned") if t.status == "backlog" else None
                    running[pool.submit(self.execute, self.store.get_task(t.id))] = t.id
                    started += 1
                if not running:
                    break
                done, _ = wait(list(running), return_when=FIRST_COMPLETED)
                for f in done:
                    tid = running.pop(f)
                    t = self.store.get_task(tid)
                    self.log(f"{tid} -> {t.status if t else '?'}")
        self.close_delegated()

    # ------------------------------------------------------------- planning
    def discover(self) -> Task:
        existing = self.store.tasks(kind="discovery")
        if existing:
            return existing[0]
        return self.create_task(title="Project discovery: official project specification", department="product",
                                kind="discovery", agent="cpo", stage="discovery", risk="critical", complexity=3,
                                priority=0, milestone="M0",
                                description="Turn the founder's plan into the official project specification files.",
                                acceptance=["All eight PROJECT_*.md files exist and are consistent with PLAN.md",
                                            "Requirements are numbered and each has acceptance criteria",
                                            "Roadmap milestones follow the plan's build order",
                                            "Open questions are listed with the default assumed"])  # type: ignore[return-value]

    def plan(self, milestones: list[str], feedback: str | None = None) -> list[Task]:
        if not self.store.approved("vision", "PROJECT_VISION.md"):
            raise RuntimeError("project vision not approved yet (run discovery and approve its human gate)")
        pm = self.registry.dept("project-management")
        rev = len(self.store.q("SELECT 1 FROM tasks WHERE kind='plan' AND title LIKE ?", (f"Delivery plan for {', '.join(milestones)}%",)))
        suffix = f" (revision {rev + 1})" if feedback and rev else ""
        holder = self.create_task(title=f"Delivery plan for {', '.join(milestones)}{suffix}", department="project-management",
                                  kind="plan", agent=pm.lead.id, stage="requirements", risk="low", complexity=4,
                                  priority=0, milestone=milestones[0])
        holder = holder or next(t for t in self.store.tasks(kind="plan") if t.title.endswith(", ".join(milestones) + suffix))
        if holder.status == "completed":
            return [t for t in self.store.tasks() if t.milestone in milestones and t.kind == "work"]
        self.store.set_status(holder, "in_progress")
        wt = self.git.worktree(f"{holder.id}-plan", f"orch/read/{holder.id}")
        self.git.run("reset", "-q", "--hard", self.git.int_ref, "--", cwd=wt)
        depts = "\n".join(f"- {d.id}: {', '.join(d.write[:4])}" for d in self.registry.departments.values())
        prompt = prompts.PLAN_TAIL.format(milestones=", ".join(milestones), departments=depts,
                                          max_tasks=self.ex["max_tasks_per_milestone"])
        existing = [f"- {t.id} [{t.department}] {t.title} ({t.status})" for t in self.store.tasks(kind="work")][:80]
        if existing:
            prompt += "\n\nAlready planned/completed tasks (do not duplicate; you may depend on their ids):\n" + "\n".join(existing)
        if feedback:
            prompt += ("\n\nHUMAN REVIEWER FEEDBACK (highest priority; plan only the additional tasks needed to address it):\n"
                       + feedback)
        res = self.call_agent(holder, pm.lead, pm, "plan", prompt, schemas.PLAN, wt, tools=["Read", "Glob", "Grep"])
        self.git.remove_worktree(f"{holder.id}-plan")
        if not res.ok:
            self.store.set_status(holder, "failed", reason=res.error)
            raise RuntimeError(f"planning failed: {res.error}")
        created: list[Task] = []
        ref_to_id: dict[str, str] = {}
        pending: list[tuple[Task, list[str]]] = []
        existing_ids = {t.id for t in self.store.tasks()}
        for m in res.output.get("milestones", []):
            for i, raw in enumerate(m.get("tasks", [])[: int(self.ex["max_tasks_per_milestone"])]):
                if raw.get("department") not in self.registry.departments:
                    self.store.event("plan_invalid_department", holder.id, pm.lead.id, task=raw.get("title"),
                                     department=raw.get("department"))
                    continue
                t = self.create_task(actor=pm.lead.id, title=raw["title"][:160], department=raw["department"],
                                     description=raw.get("description", ""), agent=raw.get("agent"),
                                     milestone=m["id"], stage=raw.get("stage", "development"),
                                     risk=raw.get("risk", "medium"), complexity=int(raw.get("complexity", 2)),
                                     acceptance=raw.get("acceptance", []), requirements=raw.get("requirements", []),
                                     priority=10 + i, depth=1)
                if t:
                    ref_to_id[raw["ref"]] = t.id
                    pending.append((t, raw.get("depends_on") or []))
                    created.append(t)
        for t, refs in pending:
            t.depends_on = [ref_to_id.get(r, r) for r in refs if ref_to_id.get(r, r) in ref_to_id.values() or r in existing_ids]
            self.store.save_task(t)
        holder.result["summary"] = res.output.get("summary", "")[:1500]
        self.store.save_task(holder)
        self.store.set_status(holder, "completed", created=len(created))
        with self.merge_lock:
            self.board.sync()
        return created

    # ------------------------------------------------------------- scouting
    def scout(self, label: str | None = None) -> Task | None:
        """Competitive-intelligence / open-source scan. Findings land on the Vision Board as proposals for the human."""
        if "competitive-intelligence" not in self.registry.departments:
            raise RuntimeError("competitive-intelligence department not configured in orchestration/departments.toml")
        label = label or time.strftime("%Y-%m-%d")
        return self.create_task(title=f"Competitive and open-source scan ({label})", department="competitive-intelligence",
                                kind="scout", agent="ci-director", stage="research", risk="low", complexity=3, priority=5,
                                description="Find competitors and similar open-source projects (GitHub and other sources), "
                                            "the features they have that we lack, and components we can reuse.",
                                acceptance=["LANDSCAPE.md lists relevant competitors/OSS projects with URLs, stars, license and activity",
                                            "GAPS.md ranks missing features with evidence URLs",
                                            "Each proposal cites sources and states license risk",
                                            "Nothing out of scope (PROJECT_SCOPE.md) is proposed"])

    # ------------------------------------------------------------- proposals
    def decide_proposal(self, pid: str, accept: bool, by: str, note: str = "", department: str | None = None) -> dict:
        """Project Manager / human decision on a Vision Board proposal. Accepted proposals become official work."""
        rows = self.store.q("SELECT * FROM proposals WHERE id=?", (pid,))
        if not rows:
            raise KeyError(pid)
        p = rows[0]
        if p["status"] != "pending":
            return p
        task_id = None
        if accept and not p["title"].lower().startswith("open question"):
            t = self.create_task(actor=by, title=p["title"][:160], department=department or p["department"],
                                 description=f"Accepted proposal {pid}.\nProblem: {p['problem']}\n"
                                             f"Recommendation: {p['recommendation']}\nEvidence: {p['evidence']}",
                                 stage="maintenance", risk="medium",
                                 acceptance=[f"Implements the accepted recommendation of {pid}"])
            task_id = t.id if t else None
        self.store.x("UPDATE proposals SET status=?, decided_by=?, decision_note=?, task_created=? WHERE id=?",
                     ("accepted" if accept else "rejected", by, note, task_id, pid))
        self.store.event("proposal_decided", task_id, by, id=pid, accepted=accept)
        return self.store.q("SELECT * FROM proposals WHERE id=?", (pid,))[0]

    # -------------------------------------------------------------- reporting
    def summary(self) -> dict:
        from ..dashboard.metrics import metrics
        return metrics(self)
