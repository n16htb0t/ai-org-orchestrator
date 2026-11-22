"""Central orchestration engine: scheduling, delegation, execution, gates, integration, recovery."""
from __future__ import annotations

import json
import os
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
from ..core.errors import BudgetExceeded, GateBypassError, QuotaPause, SelfApprovalError, TaskStopped
from ..core.models import STAGES, TERMINAL, AgentResult, Task, new_id
from ..gitops.git import ORCH_IDENTITY, Git, GitError
from ..permissions.permissions import PermissionManager
from ..providers.base import AgentCall, Provider, get_provider
from ..registry.registry import Agent, Department, Registry
from ..routing.router import ModelRouter
from ..state.store import Store
from ..workflow.gates import GatePipeline
from ..human.control import HumanControl
from ..human.notify import Notifier
from ..memory.memory import Memory
from ..skills.skills import Skills
from ..gitops.sync import GitHubSync
from ..orgdesign.designer import OrgDesigner
from ..workflow.watchdog import Watchdog
from .layout import Layout, load_policy as _load_policy, state_dir

PKG = Path(__file__).resolve().parent.parent


def load_policy(repo: Path) -> dict:
    """.ai-org/config/policy.toml, then orchestration/policy.toml (legacy), then the packaged default."""
    return _load_policy(repo)


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


class Orchestrator:
    def __init__(self, repo: str | Path, provider: Provider | None = None, policy: dict | None = None):
        self.repo = Path(repo).resolve()
        self.policy = policy or load_policy(self.repo)
        proj = self.policy["project"]
        self.layout = Layout.from_policy(self.policy)
        self.state_dir = state_dir(self.repo)
        reg_path = self.repo / self.layout.cfg("departments.toml")
        self.store = Store(self.state_dir / "state.db")
        # Names are assigned once and persisted, so adding departments never renames existing agents.
        known = json.loads(self.store.kv_get("agent_names") or "{}")
        self.registry = Registry.load(reg_path if reg_path.exists() else None, names=known, layout=self.layout)
        names = {a.id: a.name for a in self.registry.agents.values()}
        if names != known:
            self.store.kv_set("agent_names", json.dumps({**known, **names}))
        self.git = Git(self.repo, proj["main_branch"], proj["integration_branch"], wt_root=self.state_dir / "worktrees")
        self.perm = PermissionManager(self.registry, self.layout, proj.get("default_code_owner", "backend")
                                      if proj.get("default_code_owner", "backend") in self.registry.departments else None)
        self.router = ModelRouter(self.policy)
        self.ctx = ContextBuilder(self.store, self.policy)
        self.gates = GatePipeline(self)
        self.board = Board(self)
        # An explicit instance serves every department (no failover); otherwise providers come from the registry.
        from ..providers.base import ProviderPool
        self.providers = ProviderPool(self.policy, fixed=provider)
        self.provider = provider or self.providers.get(self.router.provider)
        self.ex = self.policy["execution"]
        self.project_name = self.store.kv_get("project_name") or self.repo.name
        self.preauth: set[str] = set(json.loads(self.store.kv_get("preauth") or "[]"))
        h = self.policy.get("human", {})
        self.human = {"name": h.get("name", "You"), "handle": h.get("handle", ""),
                      "title": h.get("title", "Project Owner & Main Reviewer"),
                      "review_level": h.get("review_level", "critical"),
                      "milestone_signoff": bool(h.get("milestone_signoff", True)),
                      "merge_approval": h.get("merge_approval", "supervisor")}
        # Company use: more humans with roles. The [human] owner is always first and has every permission.
        self.humans = [{"name": self.human["name"], "handle": self.human["handle"], "roles": ["owner"]}] + [
            {"name": x["name"], "handle": x.get("handle", ""), "roles": list(x.get("roles", ["reviewer"]))}
            for x in self.policy.get("humans", []) if x.get("name") and x.get("name") != self.human["name"]]
        self.log = lambda msg: print(f"[orch {time.strftime('%H:%M:%S')}] {msg}", flush=True)
        self.notifier = Notifier(self.policy, self.store)
        self.control = HumanControl(self)
        self.memory = Memory(self)
        self.skills = Skills(self.repo, self.policy, self.registry)
        self.prs = GitHubSync(self)
        self.org = OrgDesigner(self)
        self.watchdog = Watchdog(self)
        self.merge_lock = threading.Lock()     # integration queue (long: merge + integration tests)
        self._reserve_lock = threading.Lock()
        self.reserved: dict[str, float] = {}   # in-flight spend estimates per department
        sb = self.policy.get("sandbox", {})
        self.sandbox_rw: list[str] | None = (list(sb.get("rw", [])) if sb.get("enabled", True) and shutil.which("bwrap")
                                             else None)

    def sandbox_for(self, dept: Department) -> list[str] | None:
        """Writable paths + hidden secret paths for this department's agents (None = no OS sandbox)."""
        if self.sandbox_rw is None:
            return None
        hide = list(self.policy.get("sandbox", {}).get("hide", []))
        if any(c.startswith("gh ") for c in dept.bash_extra):        # read-only GitHub scouting needs the gh token
            hide = [h for h in hide if "/.config/gh" not in h]
        return self.sandbox_rw + ["!" + h for h in hide]

    # ------------------------------------------------------------------ humans & roles
    ROLE_ACTIONS = {
        "owner": {"*"},
        "maintainer": {"approve", "changes", "hold", "unhold", "note", "answer", "stop", "retry", "unblock",
                       "pause", "resume", "directive", "memory", "task", "revert"},
        "reviewer": {"approve", "changes", "hold", "unhold", "note", "answer"},
        "observer": set(),
    }
    OWNER_ONLY = {"override", "release", "org", "budget", "vision", "cancel"}

    def human_by(self, name_or_handle: str | None) -> dict | None:
        key = (name_or_handle or "").lstrip("@").lower().removeprefix("human:")
        for h in self.humans:
            if key and key in (h["name"].lower(), h["handle"].lstrip("@").lower()):
                return h
        return None

    def can(self, who: str | None, action: str) -> bool:
        """Role check for human actions. Only the owner may override, release, change the org, raise budgets."""
        h = self.human_by(who) if who else self.humans[0]
        if not h:
            return False
        acts = set().union(*(self.ROLE_ACTIONS.get(r.split(":")[0], set()) for r in h["roles"]))
        if "*" in acts:
            return True
        if action in self.OWNER_ONLY:
            return False
        return action in acts or any(r == f"approver:{action}" for r in h["roles"])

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
        """Spend + in-flight reservations must stay under budget, so parallel calls cannot jointly overshoot.
        `[budgets] enabled = false` (the default) turns money limits off: scale comes from the machine instead."""
        if not self.policy.get("budgets", {}).get("enabled", False):
            return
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
        if self.control.stop_requested(task.id):
            raise TaskStopped(task.id)
        paused, why = self.control.paused()
        if paused and "usage limit" in why:
            raise QuotaPause(why)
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
        log_path = self.state_dir / "logs" / task.id / f"{n:02d}-{purpose}-{agent.id}.jsonl"
        call = AgentCall(agent_id=agent.id, department=dept.id,
                         system_prompt=prompts.system_prompt(
                             agent, dept, self.project_name, [d["text"] for d in self.store.directives()],
                             self.skills.render(agent, dept), f"{self.human['name']} ({self.human['title']})"),
                         prompt=prompt, cwd=cwd,
                         model=route.model, fallback_model=route.fallback, schema=schema, tools=tools or dept.tools,
                         bash_allow=self.policy.get("agent_bash_allow", {}).get("commands", []) + dept.bash_extra,
                         budget_usd=route.budget_usd, timeout_sec=int(self.ex["agent_timeout_sec"]),
                         purpose=purpose, task_id=task.id, log_path=log_path, sandbox_rw=self.sandbox_for(dept))
        run_ref: dict = {}
        call.on_start = lambda pid: self.store.set_run_pid(run_ref["id"], pid) if "id" in run_ref else None
        ctx_docs = prompt.count("\n### ")
        retries = int(self.ex["transient_retries"])
        res: AgentResult | None = None
        # Provider for this department (override, else default), then the failover list. An explicit provider
        # instance (tests, embedding) serves everything without failover.
        fixed = self.providers.fixed is not None
        chain = [self.router.provider] if fixed else self.router.provider_chain(dept.id)
        for pi, pname in enumerate(chain):
            last = pi == len(chain) - 1
            provider = self.provider if fixed else self.providers.get(pname)
            proute = route if fixed else self.router.for_provider(route, pname)
            call.model, call.fallback_model, call.budget_usd = proute.model, proute.fallback, proute.budget_usd
            call.prompt = prompt
            i, net_waited = -1, 0.0
            while i < retries + 1:
                i += 1
                self.log(f"{task.id} {purpose:<13} {agent.display} ({call.model if fixed else pname + ':' + call.model})")
                run_id = self.store.start_run(task.id, agent.id, dept.id, purpose, call.model, str(log_path), len(call.prompt))
                run_ref["id"] = run_id
                res = provider.run(call)
                self.store.end_run(run_id, res.ok, res.error)
                self.store.record_usage(task.id, agent.id, dept.id, purpose, res, len(call.prompt), ctx_docs)
                if self.control.stop_requested(task.id):
                    raise TaskStopped(task.id)
                if not res.ok and res.error_class == "quota":
                    if not last:
                        break                                # another provider may still have capacity
                    self.control.pause_for_quota(res.error or "")
                    raise QuotaPause(res.error or "usage limit")
                if res.ok:
                    return res
                if res.error_class == "network" and net_waited < float(self.ex.get("network_wait_sec", 1800)):
                    # offline (DNS/connection): wait for the network and retry the same call; nothing is charged
                    self.store.event("network_down", task.id, agent.id, purpose=purpose, error=(res.error or "")[:200])
                    net_waited += self.wait_for_network(float(self.ex.get("network_wait_sec", 1800)) - net_waited)
                    i -= 1
                    continue
                self.store.event("agent_failure", task.id, agent.id, purpose=purpose, error=res.error,
                                 error_class=res.error_class, attempt=i + 1, provider=pname)
                if res.error_class == "fatal" and not last:
                    break
                if res.error_class == "transient" and i < retries:
                    time.sleep(float(self.ex["backoff_base_sec"]) * (2 ** i))
                    continue
                if res.error_class in ("transient", "timeout") and i >= retries:
                    alt = self.router.downgrade(proute)      # alternative model routing
                    if alt and i == retries:
                        call.model, call.fallback_model, call.budget_usd = alt.model, None, alt.budget_usd
                        self.store.event("model_reroute", task.id, agent.id, model=alt.model)
                        continue
                if res.error_class == "invalid_output" and i == 0:
                    call.prompt = prompt + "\n\nIMPORTANT: you must finish by returning the structured JSON result."
                    continue
                break
            if last or res is None or res.error_class not in ("fatal", "quota", "transient"):
                return res  # type: ignore[return-value]
            self.store.event("provider_failover", task.id, agent.id, purpose=purpose, error_class=res.error_class,
                             error=(res.error or "")[:300], from_provider=pname, to_provider=chain[pi + 1])
            self.log(f"{task.id} provider {pname} failed ({res.error_class}); failing over to {chain[pi + 1]}")
        return res  # type: ignore[return-value]

    def wait_for_network(self, max_sec: float, host: str = "api.anthropic.com") -> float:
        """Block until `host` resolves and accepts a TCP connection (or max_sec passes). Returns seconds waited."""
        import socket
        t0, delay = time.time(), float(self.ex.get("network_probe_sec", 15))
        self.log(f"network unreachable; waiting up to {int(max_sec)}s for it to come back")
        while time.time() - t0 < max_sec:
            try:
                socket.create_connection((host, 443), timeout=5).close()
                break
            except OSError:
                time.sleep(min(delay, max(0.0, max_sec - (time.time() - t0))) or 0.01)
        return max(time.time() - t0, 0.01)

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
        tasks = self.store.tasks()
        by = {t.id: t for t in tasks}
        for t in tasks:
            if t.status not in ("backlog", "assigned") or t.kind == "plan":
                continue
            gone = [d for d in t.depends_on if d in by and by[d].status == "cancelled"]
            if gone:
                # a cancelled dependency (superseded/obsolete) no longer gates anything: drop it, keep going
                t.depends_on = [d for d in t.depends_on if d not in gone]
                self.store.save_task(t)
                self.store.event("cancelled_dependency_dropped", t.id, "orchestrator", deps=gone)
            deps = [by.get(d) or self.store.get_task(d) for d in t.depends_on]
            if any(d is None or d.status == "failed" for d in deps):
                self.store.set_status(t, "blocked", reason="dependency failed")
                self.store.add_message("orchestrator", "project-management", "escalation", t.id,
                                       {"reason": "dependency failed or missing", "deps": t.depends_on})
                continue
            if all(d.status == "completed" for d in deps):  # type: ignore[union-attr]
                out.append(t)
        # priority inheritance: a task that something urgent waits on is as urgent as that task
        eff = {t.id: t.priority for t in tasks}
        for _ in range(6):
            changed = False
            for t in tasks:
                if t.status in ("completed", "cancelled", "failed"):
                    continue
                for d in t.depends_on:
                    if d in eff and eff[t.id] < eff[d]:
                        eff[d] = eff[t.id]; changed = True
            if not changed:
                break
        out.sort(key=lambda t: (eff.get(t.id, t.priority), t.created_at or 0))
        return out

    def recover(self) -> None:
        """Resume after crash/restart: in-flight work returns to the queue; branches keep the work."""
        for t in self.store.tasks():
            if t.status == "review" and t.result.get("work_sha") and t.branch:
                t.result["resume_gates"] = True    # work is committed: re-run gates only, don't redo the work
                self.store.save_task(t)
                self.store.set_status(t, "assigned", reason="recovered after restart (resuming gates)")
            elif t.status in ("in_progress", "review"):
                t.attempts = max(0, t.attempts - 1)   # an interrupted attempt is not the task's failure
                self.store.save_task(t)
                self.store.set_status(t, "assigned", reason="recovered after restart (attempt not counted)")
        for r in self.store.q("SELECT id FROM runs WHERE status='running'"):
            self.store.end_run(r["id"], False, "interrupted by restart")
        self.kill_orphan_agents()
        self.remove_stale_check_containers()
        self.repair_dependency_cycles()

    def remove_stale_check_containers(self) -> None:
        """Department checks start throwaway containers (orchverify*/orchdb*); a crash or reboot can leave them
        behind (and restart policies bring them back). Nothing is running checks during recovery, so remove them."""
        if not shutil.which("docker"):
            return
        try:
            names = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True,
                                   timeout=30).stdout.split()
            # names are orchdb<pid>/orchverify<pid> (+ suffixes) from the check's shell: only remove containers
            # whose check process is gone - never live checks of a concurrent run or another project
            stale = [n for n in names if n.startswith(("orchverify", "orchdb")) and not _pid_alive(n)]
            if stale:
                subprocess.run(["docker", "rm", "-f", *stale], capture_output=True, timeout=120)
                for kind in ("volume", "network"):
                    ls = subprocess.run(["docker", kind, "ls", "-q" if kind == "volume" else "--format={{.Name}}"],
                                        capture_output=True, text=True, timeout=30).stdout.split()
                    left = [x for x in ls if x.startswith("orchverify") and not _pid_alive(x)]
                    if left:
                        subprocess.run(["docker", kind, "rm", *left], capture_output=True, timeout=60)
                self.store.event("stale_containers_removed", None, "orchestrator", names=stale[:20])
        except (subprocess.SubprocessError, OSError):
            pass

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

    def _hand_to_dependent(self, task: Task, reason: str) -> bool:
        """Out of attempts, but a task in another department waits on this one: the pair probably only works
        together (e.g. a migration and the ORM models). Bundle this work into that dependent instead of failing;
        its gates (incl. this department's checks) verify the combined change. Once per task."""
        if task.result.get("handed_to") or not task.branch or not self.git.branch_diff_paths(task.branch) \
                or not self.ex.get("hand_failed_work_to_dependent", True):
            return False
        deps = [t for t in self.store.tasks() if task.id in t.depends_on and t.department != task.department
                and t.status not in ("completed", "cancelled", "failed") and t.kind == "work"]
        if not deps:
            return False
        carrier = deps[0]
        carrier.depends_on = [d for d in carrier.depends_on if d != task.id]
        self.store.save_task(carrier)
        self._bundle(carrier, [task.id], f"{task.id} could not pass alone: {reason}")
        task.result["handed_to"] = carrier.id
        task.attempts = 0
        task.depends_on = list(dict.fromkeys(task.depends_on + [carrier.id]))
        self.store.save_task(task)
        self.store.set_status(task, "backlog", reason=f"handed to {carrier.id}: merges together with it")
        c = self.store.get_task(carrier.id)
        if c.status == "blocked":
            self.store.set_status(c, "backlog", reason=f"carries {task.id}")
        self.store.event("handed_to_dependent", task.id, "orchestrator", carrier=carrier.id, reason=reason[:200])
        return True

    def _reject(self, task: Task, reason: str, feedback: str) -> None:
        task.feedback.append(feedback[:3000])
        self.store.event("rejected", task.id, "orchestrator", reason=reason)
        if task.attempts >= int(self.ex["max_attempts"]) and self._hand_to_dependent(task, reason):
            return
        if task.attempts >= int(self.ex["max_attempts"]):
            self.store.set_status(task, "failed", reason=f"attempts exhausted: {reason}")
            self.store.add_message("orchestrator", "project-management", "escalation", task.id,
                                   {"reason": reason, "feedback": feedback[:1500]})
        else:
            self.store.set_status(task, "rejected", reason=reason)
            self.store.set_status(task, "assigned", reason="returned to owning department")

    def _requests_from_blockers(self, task: Task, out: dict) -> list[str]:
        """An agent blocked on files another department owns but filed no request: file it for them."""
        text = " ".join(out.get("blockers", [])) + " " + str(out.get("summary", ""))
        files = self.git.run("ls-tree", "-r", "--name-only", self.git.int_ref, check=False).splitlines()
        owners: dict[str, list[str]] = {}
        for tok in set(re.findall(r"[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]*)+", text)):
            tok = tok.removeprefix("./").rstrip("./")
            match = [f for f in files if f == tok or f.startswith(tok.rstrip("/") + "/") or f.endswith("/" + tok.rstrip("/"))
                     or ("/" + tok.rstrip("/") + "/") in ("/" + f)]
            for f in match[:20]:
                for d in self.perm.owner_of(f):
                    if d != task.department:
                        owners.setdefault(d, []).append(tok)
                        break
        reqs = [{"to_department": d, "title": f"Unblock {task.id}: {task.title}"[:150],
                 "description": f"{task.department} is blocked on files you own ({', '.join(sorted(set(toks))[:6])}).\n"
                                f"Blocker: {' '.join(out.get('blockers', []))[:1500]}", "blocking": True}
                for d, toks in owners.items()]
        return self._spawn_requests(task, reqs[:3], blocking_only=True) if reqs else []

    def _spawn_requests(self, task: Task, requests: list[dict], blocking_only: bool = False) -> list[str]:
        ids = []
        for r in requests[:4]:
            if blocking_only and not r.get("blocking", True):
                continue
            to = r.get("to_department", "")
            owner = self._owner_of_named_files(f"{r.get('title', '')} {r.get('description', '')}", task.department)
            if owner and owner != to:
                # agents guess ownership wrong (e.g. "QA owns app/tests/integration"): send it to the real owner
                self.store.event("request_rerouted", task.id, task.department, requested=to, owner=owner)
                to = owner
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

    def _owner_of_named_files(self, text: str, exclude: str) -> str | None:
        """The department owning the files a request names, when they all share one owner (else None)."""
        owners: set[str] = set()
        for tok in set(re.findall(r"[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+\.[A-Za-z0-9]+", text)):
            found = [d for d in self.perm.owner_of(tok.removeprefix("./").rstrip("/")) if d != exclude]
            if found:
                owners.add(found[0])
        return owners.pop() if len(owners) == 1 else None

    # ------------------------------------------------------------ question triage
    def triage_question(self, task: Task, asker: Agent, d: Department, wt: Path, q: dict) -> tuple[dict, bool]:
        """A senior lead screens each agent question: technical ones are answered here (no human round trip);
        genuine owner decisions go to the human rewritten with context, options and a recommendation.
        Returns (question for the human, answered_by_lead)."""
        if not self.human.get("question_triage", True):
            return q, False
        lead = d.lead or asker
        before = set(self.git.changed_paths(wt))
        prompt = self.ctx.build(task, wt, d.write) + "\n\n" + prompts.render(
            prompts.QUESTION_TRIAGE_TAIL, self.layout, asker=asker.display, task_id=task.id, title=task.title,
            question=str(q.get("question", ""))[:1000], context=str(q.get("context", ""))[:1500] or "(none)",
            options=", ".join(q.get("options") or []) or "(none)", spec_where=self.layout.spec_where)
        try:
            res = self.call_agent(task, lead, d, "question_triage", prompt, schemas.TRIAGE, wt,
                                  tools=[t for t in (d.tools or []) if t in ("Read", "Grep", "Glob", "Bash")] or None)
        except (TaskStopped, QuotaPause):
            raise
        except Exception as e:   # noqa: BLE001 - triage is best effort; the human still gets the question
            self.store.event("question_triage_error", task.id, lead.id, error=str(e)[:300])
            return q, False
        stray = [p for p in self.git.changed_paths(wt) if p not in before]
        if stray:   # triage is read-only: never let it change the asker's work
            self.git.revert_paths(wt, stray)
        out = res.output if res.ok else {}
        if out.get("decision") == "answer" and str(out.get("answer", "")).strip():
            ans = str(out["answer"]).strip()
            self.store.add_note(task.id, f"agent:{lead.id}",
                                f"Answer from {lead.display} to your question “{q.get('question', '')}”: {ans}", "note")
            self.store.event("question_answered_by_lead", task.id, lead.id, question=str(q.get("question", ""))[:300],
                             answer=ans[:600], reason=str(out.get("reason", ""))[:300])
            return q, True
        if out.get("decision") == "human":
            q = dict(q, question=out.get("question") or q.get("question", ""),
                     context=out.get("context") or q.get("context", ""),
                     options=out.get("options") or q.get("options") or [],
                     recommendation=out.get("recommendation") or q.get("recommendation", ""))
        return q, False

    # ------------------------------------------------------------ co-changes (dependency cycles)
    def _open(self, tid: str) -> Task | None:
        t = self.store.get_task(tid)
        return t if t and t.status not in ("completed", "cancelled", "failed") else None

    def _reaches(self, start: str, target: str) -> bool:
        """True if open task `start` waits, directly or transitively, on `target`."""
        seen, stack = set(), [start]
        while stack:
            cur = stack.pop()
            if cur == target:
                return True
            if cur in seen:
                continue
            seen.add(cur)
            t = self._open(cur)
            if t:
                stack.extend(d for d in t.depends_on if self._open(d))
        return False

    def _bundle(self, carrier: Task, partners: list[str], reason: str) -> None:
        """Two departments' changes that only work together (e.g. ORM models + their migration) would wait on each
        other forever. The carrier takes the partners' branch commits, is gated once on the combined change and,
        when it merges, the partners complete with it. Each department still only writes its own files."""
        partners = [p for p in dict.fromkeys(partners) if p != carrier.id]
        if not partners:
            return
        bundled = carrier.result.setdefault("bundled", [])
        bundled += [p for p in partners if p not in bundled]
        carrier.depends_on = [d for d in carrier.depends_on if d not in partners]
        carrier.feedback.append(
            f"Your change and {', '.join(partners)} only work together, so their committed work is merged into your "
            "branch and everything is gated and merged as one change. You own the combined change: you may also edit "
            "the files of the bundled tasks' departments when needed (e.g. re-chain their migration after the current "
            "head); their department checks run on your branch too. Make the combined change pass.")
        self.store.save_task(carrier)
        self.store.event("bundled", carrier.id, "orchestrator", partners=partners, reason=reason[:300])

    def _merge_bundled(self, task: Task, wt: Path) -> None:
        for pid in task.result.get("bundled", []):
            p = self.store.get_task(pid)
            if not p or not p.branch or not self.git.branch_exists(p.branch) or p.status == "completed":
                continue
            r = subprocess.run(["git", *ORCH_IDENTITY, "merge", "--no-edit", "-m", f"{task.id}: bundle {pid} ({p.department})",
                                f"refs/heads/{p.branch}"], cwd=wt, capture_output=True, text=True)
            if r.returncode != 0:
                self.git.run("merge", "--abort", cwd=wt, check=False)
                task.feedback.append(f"Could not merge the bundled branch of {pid} automatically (conflict): "
                                     f"{(r.stdout + r.stderr)[-600:]}")
                self.store.event("bundle_merge_conflict", task.id, "orchestrator", partner=pid)

    def _complete_bundled(self, task: Task, sha: str) -> None:
        stack = list(task.result.get("bundled", []))
        while stack:
            p = self._open(stack.pop())
            if not p:
                continue
            stack += p.result.get("bundled", [])
            self.store.set_status(p, "completed", commit=sha, reason=f"merged together with {task.id}")
            self.store.event("integrated_with", p.id, "orchestrator", carrier=task.id, commit=sha)
            try:
                self.prs.integrated(p, sha)
            except Exception:   # noqa: BLE001 - a GitHub hiccup must not undo a merge
                pass
            self.git.remove_worktree(p.id)

    def repair_dependency_cycles(self) -> int:
        """Break wait-for cycles left by older runs: the deepest task in each cycle carries the others."""
        fixed = 0
        for _ in range(100):
            cycle = self._find_cycle()
            if not cycle:
                break
            by = {i: self.store.get_task(i) for i in cycle}
            files = [f for i in cycle if by[i].branch for f in self.git.branch_diff_paths(by[i].branch)]

            def can_fix(i: str) -> int:   # carrier = the department that may edit most of the combined change
                return sum(1 for f in files if self.perm.can_write(by[i].department, f))
            carrier = max(cycle, key=lambda i: (can_fix(i), by[i].depth, i))
            self._bundle(by[carrier], [i for i in cycle if i != carrier], "dependency cycle found on recovery")
            fixed += 1
        return fixed

    def _find_cycle(self) -> list[str]:
        tasks = {t.id: t for t in self.store.tasks() if t.status not in ("completed", "cancelled", "failed")}
        color: dict[str, int] = {}
        for root in tasks:
            if color.get(root):
                continue
            path, stack = [], [(root, iter(tasks[root].depends_on))]
            color[root] = 1; path.append(root)
            while stack:
                node, it = stack[-1]
                nxt = next((d for d in it if d in tasks), None)
                if nxt is None:
                    color[node] = 2; path.pop(); stack.pop()
                elif color.get(nxt) == 1:
                    return path[path.index(nxt):]
                elif not color.get(nxt):
                    color[nxt] = 1; path.append(nxt); stack.append((nxt, iter(tasks[nxt].depends_on)))
        return []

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
            self.notifier.send("approval", "Budget reached", str(e))
        except TaskStopped:
            task = self.store.get_task(task.id) or task
            self.control.clear_stop(task.id)
            if self.store.kv_get(f"restart:{task.id}") == "1":     # human sent a note with "restart now"
                self.store.kv_set(f"restart:{task.id}", "0")
                task.attempts = max(0, task.attempts - 1)
                self.store.save_task(task)
                self.store.set_status(task, "assigned", actor="human", reason="restarted with new human instructions")
            else:
                self.store.set_status(task, "blocked", actor="human", reason="stopped by human")
        except QuotaPause as e:
            task = self.store.get_task(task.id) or task
            if task.status in ("in_progress", "review"):
                task.attempts = max(0, task.attempts - 1)            # a provider limit is not the task's fault
                if task.result.get("work_sha"):
                    task.result["resume_gates"] = True
                self.store.save_task(task)
                self.store.set_status(task, "assigned", reason=f"provider usage limit: {str(e)[:120]}")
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
        prompt = self.ctx.build(task, wt, []) + self.human_context(task) + prompts.DECOMPOSE_TAIL.format(
            max_sub=self.ex["max_subtasks_per_decomposition"], roster=roster,
            max_hires=self.policy.get("org", {}).get("max_hires_per_department", 3))
        res = self.call_agent(task, d.lead, d, "decompose", prompt, schemas.DECOMPOSE, wt,
                              tools=["Read", "Glob", "Grep"])
        self.git.remove_worktree(f"{task.id}-plan")
        task.result["decomposed"] = True
        if not res.ok:
            self.store.event("decompose_failed", task.id, d.lead.id, error=res.error)
            self.store.set_status(task, "assigned", reason="decomposition failed; executing directly")
            return False
        for h in (res.output.get("hire") or [])[:2]:
            self.hire(d, h, by=d.lead.id)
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
                     depends_on=list(task.depends_on), depth=task.depth + 1,
                     result={"paths": s.get("paths") or []})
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

    def human_context(self, task: Task) -> str:
        """Human notes/answers on this task + relevant team memory (lessons, facts, owner guidance)."""
        parts = []
        notes = self.store.notes_for(task.id)
        if notes:
            parts.append(f"## INSTRUCTIONS FROM {self.human['name'].upper()} ({self.human['title']}) — highest priority\n" +
                         "\n".join(f"- {n['text']}" for n in notes[-8:]))
        mem = self.memory.render(task)
        if mem:
            parts.append(mem)
        return ("\n\n" + "\n\n".join(parts)) if parts else ""

    # ------------------------------------------------------------- undo & forecast
    def revert_task(self, task_id: str, by: str, reason: str = "") -> str:
        """Undo a merged task: revert its integration merge on `integration` and reopen it with the reason as feedback."""
        rows = self.store.q("SELECT commit_sha FROM integrations WHERE task_id=? AND result='merged' ORDER BY id DESC LIMIT 1",
                            (task_id,))
        if not rows:
            raise ValueError(f"{task_id} has no merged integration to revert")
        sha = rows[0]["commit_sha"]
        with self.merge_lock, self.git.lock:
            wt = self.git.worktree("_revert", "orch/revert")
            self.git.run("reset", "-q", "--hard", self.git.int_ref, "--", cwd=wt)
            parents = self.git.run("rev-list", "--parents", "-n", "1", sha, cwd=wt).split()
            args = ["revert", "--no-edit"] + (["-m", "1"] if len(parents) > 2 else []) + [sha]
            self.git.run(*args, cwd=wt, identity="AI Orchestrator")
            new = self.git.sha("HEAD", cwd=wt)
            self.git.ff_integration(new)
        t = self.store.get_task(task_id)
        t.feedback.append(f"{by.removeprefix('human:')} reverted your merged work: {reason or 'no reason given'}. "
                          "Redo it addressing this.")
        t.result.pop("work_sha", None)
        t.attempts = 0
        self.store.save_task(t)
        self.store.set_status(t, "assigned", actor=by, reason=f"reverted: {reason}"[:300])
        self.store.event("reverted", task_id, by, merge=sha, revert=new)
        self.push(self.git.integration)
        return new

    def forecast(self, milestone: str | None = None) -> dict:
        """Cost/time estimate for the remaining work from this project's own history (falls back to org-wide averages)."""
        done = self.store.q("SELECT t.department d, COALESCE(SUM(u.cost_usd),0) c, MIN(u.ts) a, MAX(u.ts) b "
                            "FROM tasks t JOIN usage u ON u.task_id=t.id WHERE t.status='completed' AND t.kind='work' "
                            "GROUP BY t.id")
        per_dept: dict[str, list] = {}
        for r in done:
            per_dept.setdefault(r["d"], []).append((r["c"], (r["b"] or 0) - (r["a"] or 0)))
        allc = [c for v in per_dept.values() for c, _ in v]
        alld = [d for v in per_dept.values() for _, d in v]
        avg_c = sum(allc) / len(allc) if allc else 1.5
        avg_d = sum(alld) / len(alld) if alld else 600
        open_ = [t for t in self.store.tasks() if t.kind == "work" and t.status not in ("completed", "cancelled", "delegated")
                 and (not milestone or t.milestone == milestone)]
        cost = sum((sum(c for c, _ in per_dept[t.department]) / len(per_dept[t.department]))
                   if t.department in per_dept else avg_c for t in open_)
        par = max(1, self.parallel_limits()[0])
        return {"open_tasks": len(open_), "est_cost_usd": round(cost, 2),
                "est_hours": round(len(open_) * avg_d / par / 3600, 1),
                "basis": f"{len(allc)} completed tasks (avg ${avg_c:.2f}, {avg_d / 60:.0f} min each), {par} in parallel",
                "remaining_budget_usd": round(self.total_budget() - self.store.spend(), 2)}

    def verify_not_needed(self, task: Task, wt: Path, agent: Agent, out: dict, attempt: int) -> None:
        """An agent says the work is already there. One independent reviewer call confirms it (no fake completions)."""
        rd = self.registry.gate_department("review")
        if rd.id == task.department:
            rd = self.registry.dept("architecture")
        # verify against what is actually integrated, not against this task's branch
        vwt = self.git.worktree(f"{task.id}-verify", f"orch/verify/{task.id}")
        self.git.run("reset", "-q", "--hard", self.git.int_ref, "--", cwd=vwt)
        prompt = (self.ctx.build(task, vwt, []) + prompts.NOT_NEEDED_TAIL.format(claim=str(out.get("summary", ""))[:1500]))
        try:
            res = self.call_agent(task, rd.lead, rd, "gate_review", prompt, schemas.REVIEW_GATE, vwt,
                                  tools=["Read", "Glob", "Grep", "Bash"])
        finally:
            self.git.remove_worktree(f"{task.id}-verify")
            self.git.run("branch", "-D", f"orch/verify/{task.id}", check=False)
        decision = res.output.get("decision") if res.ok else "ERROR"
        self.store.record_gate(task.id, attempt, "not_needed", rd.lead.id, decision or "ERROR",
                               self.git.sha("HEAD", cwd=wt), str(res.output.get("summary", res.error or ""))[:2000])
        if decision in ("APPROVED", "APPROVED_WITH_CHANGES"):
            task.result.update({"summary": f"No change needed (verified by {rd.lead.display}): {out.get('summary', '')}"[:1500],
                                "no_change": True})
            self.store.save_task(task)
            self.store.set_status(task, "completed", reason="verified: no change needed")
            self.git.remove_worktree(task.id)
            return
        issues = "; ".join(i.get("title", "") for i in (res.output.get("issues") or [])[:6]) if res.ok else (res.error or "")
        self._reject(task, "no-change claim not verified",
                     f"Your 'not needed' claim was not confirmed by {rd.lead.display}: {issues}. Deliver the missing work.")

    # ------------------------------------------------------------- best-of-N
    def _best_of_n_applies(self, task: Task, attempt: int) -> bool:
        risks = self.ex.get("best_of_n_risks", [])
        return attempt == 1 and task.kind == "work" and task.risk in risks and not task.result.get("best_of_n_done")

    def best_of_n(self, task: Task, wt: Path, d: Department, agent: Agent, prompt: str, out: dict, changed: list[str]):
        """Run a second, independent attempt (different specialist, same prompt) on its own branch; an independent
        judge from the reviewer department picks the better diff. The loser is discarded. Costs one extra work
        call + one judge call, so it is enabled only for the risk levels in policy `best_of_n_risks`."""
        task.result["best_of_n_done"] = True
        alt_branch = f"{task.branch}-alt"
        alt_id = f"{task.id}-alt"
        try:
            alt_wt = self.git.worktree(alt_id, alt_branch)
            self.git.run("reset", "-q", "--hard", self.git.int_ref, "--", cwd=alt_wt)
            others = [a for a in d.specialists if a.id != agent.id] or [d.lead]
            alt_agent = self.registry.pick_agent(d.id, None, f"{task.title} {task.description}") \
                if self.registry.pick_agent(d.id, None, task.title).id != agent.id else others[0]
            res = self.call_agent(task, alt_agent, d, "work", prompt, schemas.WORK, alt_wt)
            alt_changed = self.git.changed_paths(alt_wt)
            bad = self.perm.violations(d.id, alt_changed)
            if not res.ok or bad or res.output.get("status") != "done" or not alt_changed:
                self.store.event("best_of_n", task.id, "orchestrator", winner="A", reason="alternative invalid")
                return out, agent, changed
            self.git.commit_all(alt_wt, f"{task.id} (alternative): {task.title}", alt_agent.display)
            diff_a = self.git.run("diff", f"{self.git.int_ref}...HEAD", cwd=wt, check=False)[:12000]
            diff_b = self.git.run("diff", f"{self.git.int_ref}...HEAD", cwd=alt_wt, check=False)[:12000]
            judge_dept = self.registry.gate_department("review")
            jprompt = (f"Two independent implementations of task {task.id}: {task.title}\nAcceptance:\n" +
                       "\n".join(f"- {a}" for a in task.acceptance) +
                       f"\n\n## A ({agent.display})\nSummary: {out.get('summary', '')[:800]}\n```diff\n{diff_a}\n```\n"
                       f"## B ({alt_agent.display})\nSummary: {res.output.get('summary', '')[:800]}\n```diff\n{diff_b}\n```\n"
                       "Pick the one that satisfies the acceptance criteria more correctly with less, cleaner code and "
                       "better tests. Return decision APPROVED to pick A or REJECTED to pick B; explain in summary.")
            j = self.call_agent(task, judge_dept.lead, judge_dept, "gate_compare", jprompt, schemas.REVIEW_GATE, wt,
                                tools=["Read", "Glob", "Grep"])
            pick_b = j.ok and j.output.get("decision") == "REJECTED"
            self.store.event("best_of_n", task.id, judge_dept.lead.id, winner="B" if pick_b else "A",
                             reason=(j.output.get("summary", "") if j.ok else "judge failed; kept A")[:400])
            if pick_b:
                self.git.run("reset", "-q", "--hard", self.git.sha("HEAD", cwd=alt_wt), cwd=wt)
                task.agent = alt_agent.id
                return res.output, alt_agent, alt_changed
            return out, agent, changed
        finally:
            self.git.remove_worktree(alt_id)
            self.git.run("branch", "-D", alt_branch, check=False)

    def resolve_conflicts(self, task: Task, wt: Path, agent: Agent, d: Department) -> bool:
        """Merge integration into the task branch. On conflicts the owning agent resolves them in place
        (keeping its work) instead of redoing the task. Returns False only if resolution failed."""
        ok, files = self.git.merge_keep_conflicts(wt)
        if ok:
            return True
        prompt = (self.ctx.build(task, wt, d.write) + "\n" + prompts.CONFLICT_TAIL.format(files=files))
        res = self.call_agent(task, agent, d, "resolve_conflict", prompt, schemas.CONFLICT, wt)
        # what the agent itself touched: unstaged edits + new files (incoming integration changes are already staged)
        agent_edits = self.git.run("diff", "--name-only", cwd=wt, check=False).split() + \
            self.git.run("ls-files", "--others", "--exclude-standard", cwd=wt, check=False).split()
        if res.ok and res.output.get("status") == "resolved":
            self.git.run("add", "--", *files.split(), cwd=wt, check=False)   # mark resolved; markers checked next
        left = self.git.unresolved(wt)
        if res.ok and res.output.get("status") == "resolved" and not left:
            bad = self.perm.violations(d.id, [p for p in agent_edits if p not in files.split()])
            if not bad:
                self.git.commit_all(wt, f"{task.id}: merge integration (conflicts resolved by {agent.display})", agent.display)
                self.store.event("conflict_resolved", task.id, agent.id, files=files)
                return True
        self.git.run("merge", "--abort", cwd=wt, check=False)
        task.feedback.append(f"Your branch conflicted with integrated work in: {files}; automatic resolution failed, "
                             "so the branch was reset to the latest integration. Redo the change on top of it.")
        self.store.event("conflict_unresolved", task.id, agent.id, files=files)
        return False

    def execute_work(self, task: Task) -> None:
        d = self.registry.dept(task.department)
        if task.result.pop("resume_gates", False):
            wt = self.git.worktree(task.id, task.branch)
            # discard uncommitted leftovers from the interrupted gate; committed work stays
            self.git.run("reset", "-q", "--hard", "HEAD", cwd=wt)
            self.git.run("clean", "-qfd", cwd=wt, check=False)   # tolerate files a container left behind
            self.store.save_task(task)
            self.store.set_status(task, "review", attempt=task.attempts, reason="resuming gates")
            self.run_gates_and_integrate(task, wt, task.attempts)
            return
        task.attempts += 1
        attempt = task.attempts
        want = f"dept/{task.department}/{task.id}"
        if task.branch and task.branch != want and task.branch.startswith("dept/"):
            # re-routed to another department: the branch name tells CI whose rules apply, so rename it
            self.git.remove_worktree(task.id)
            if self.git.branch_exists(task.branch):
                self.git.run("branch", "-m", task.branch, want, check=False)
            self.store.event("branch_renamed", task.id, "orchestrator", old=task.branch, new=want)
            task.result.pop("pr", None); task.result.pop("pr_number", None)
            task.branch = want
        task.branch = task.branch or want
        self.store.set_status(task, "in_progress", attempt=attempt)
        wt = self.git.worktree(task.id, task.branch)
        self._merge_bundled(task, wt)
        agent = self.registry.pick_agent(d.id, task.agent, f"{task.title} {task.description}")
        task.agent = agent.id
        if not self.resolve_conflicts(task, wt, agent, d):
            # unresolvable: restart from integration, keeping the reason as feedback
            self.git.run("reset", "-q", "--hard", self.git.int_ref, "--", cwd=wt)
            task.result.pop("work_sha", None)
        elif task.result.pop("needs_sync", False) and task.result.get("work_sha"):
            # work was already gated once; after a clean conflict resolution only the gates re-run
            task.result["work_sha"] = self.git.sha("HEAD", cwd=wt)
            self.store.save_task(task)
            self.store.set_status(task, "review", attempt=attempt, reason="conflicts resolved; re-running gates")
            self.run_gates_and_integrate(task, wt, attempt)
            return
        if task.kind == "scout":
            existing = "; ".join(p["title"] for p in self.store.q("SELECT title FROM proposals ORDER BY ts DESC LIMIT 60")) or "none"
            tail = prompts.render(prompts.SCOUT_TAIL, self.layout,
                                  max_props=self.policy.get("scout", {}).get("max_proposals", 8), existing=existing)
        else:
            tail = prompts.render(prompts.DISCOVERY_TAIL if task.kind == "discovery" else prompts.WORK_TAIL, self.layout)
        prompt = self.ctx.build(task, wt, d.write) + self.human_context(task) + "\n" + tail
        res = self.call_agent(task, agent, d, "work", prompt, schemas.WORK, wt)
        if not res.ok:
            self._reject(task, f"agent failure ({res.error_class})", f"Previous attempt failed: {res.error}")
            return
        out = res.output
        changed = self.git.changed_paths(wt)
        bad = self.perm.violations(d.id, changed)
        # a carrier of bundled work owns the combined change: it may also edit the bundled departments' files
        # (those departments' checks run on it too), never protected/governance paths
        for pid in task.result.get("bundled", []):
            partner = self.store.get_task(pid)
            if partner and bad:
                bad = [p for p in bad if not self.perm.can_write(partner.department, p)]
        if bad:
            self.git.revert_paths(wt, bad)
            self.store.event("permission_violation", task.id, agent.id, paths=bad)
            self._reject(task, "permission violation",
                         f"You modified files outside your department's workspace (reverted): {bad}. "
                         "Request such changes from the owning department via `requests` instead.")
            return
        for p in out.get("proposals") or []:
            self.store.add_proposal(d.id, task.id, p)
        self.memory.learn_from_output(task, out.get("learnings") or [])
        blocking_q = rerun_answered = False
        for q in (out.get("questions") or [])[:3]:
            q, answered = self.triage_question(task, agent, d, wt, q)
            if answered:
                rerun_answered = rerun_answered or bool(q.get("blocking"))
                continue
            aid = self.control.ask(task.id, agent.id, q)
            rec = f"\nRecommended: {q['recommendation']}" if q.get("recommendation") else ""
            num = self.prs.ticket("question", f"[{task.id}] {q.get('question', '')[:120]}",
                                  f"{q.get('question')}\n\nContext: {q.get('context', '')}\nOptions: "
                                  f"{', '.join(q.get('options') or []) or 'free text'}{rec}\n\nReply `/answer <text>`.",
                                  d.id, agent.id, ref=aid)
            if num:
                self.store.kv_set(f"issue:{aid}", str(num))
            blocking_q = blocking_q or bool(q.get("blocking"))
        if rerun_answered and not blocking_q:
            # a senior lead answered what the agent was waiting for: run again with the answer, no attempt charged
            task.attempts -= 1
            self.store.save_task(task)
            self.store.set_status(task, "assigned", reason="question answered by the department lead")
            return
        if blocking_q:
            task.attempts -= 1                       # waiting on the human is not a failed attempt
            self.store.save_task(task)
            self.store.set_status(task, "blocked", reason="waiting for the human's answer", gate="question")
            return
        if out.get("status") == "not_needed" and not changed:
            if self.git.branch_diff_paths(task.branch):
                # earlier attempts already committed the work on this branch: it still has to be gated and merged
                out["status"] = "done"
                self.store.event("not_needed_has_unmerged_work", task.id, agent.id)
            else:
                self.verify_not_needed(task, wt, agent, out, attempt)
                return
        if out.get("status") == "blocked":
            dep_ids = self._spawn_requests(task, out.get("requests") or [], blocking_only=True)
            # blockers that name existing unfinished tasks become dependencies (wait instead of escalating)
            named = set(re.findall(r"\bT-[0-9a-f]{8}\b", " ".join(out.get("blockers", [])) + " " + out.get("summary", "")))
            partners = []
            for tid in sorted(named - {task.id} - set(task.depends_on)):
                other = self.store.get_task(tid)
                if other and other.status not in ("completed", "cancelled", "failed"):
                    if tid in task.result.get("bundled", []):
                        continue        # already carried by this task: blocked on it again is a real blocker
                    # the other task already waits on this one: waiting back would deadlock both -> co-change
                    (partners if self._reaches(tid, task.id) else dep_ids).append(tid)
            if partners and not dep_ids:
                # this task did its part and waits; the other side still has work to do, so it carries this one
                task.result["blockers"] = out.get("blockers", [])
                task.attempts -= 1
                self.git.commit_all(wt, f"{task.id}: work in progress (bundled into {', '.join(partners)})", agent.display)
                for pid in partners:
                    self._bundle(self.store.get_task(pid), [task.id], " ".join(out.get("blockers", []))[:300])
                task.depends_on = list(dict.fromkeys(task.depends_on + partners))
                self.store.save_task(task)
                self.store.set_status(task, "backlog", reason=f"merges together with {', '.join(partners)}")
                self.repair_dependency_cycles()
                return
            if not dep_ids:
                dep_ids += self._requests_from_blockers(task, out)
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
        if self._best_of_n_applies(task, attempt):
            out, agent, changed = self.best_of_n(task, wt, d, agent, prompt, out, changed)
        task.result.update({"summary": out.get("summary", "")[:1500], "files": changed[:200],
                            "tests_run": out.get("tests_run", []), "test_results": str(out.get("test_results", ""))[:1500],
                            "work_sha": self.git.sha("HEAD", cwd=wt)})
        self.store.save_task(task)
        self.push_branch(task.branch)
        if self.prs.open_pr(task) is None and task.result.get("pr_number"):
            self.prs.comment(task.result["pr_number"], agent.id, f"New attempt {attempt}:\n\n{task.result['summary']}")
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
        if last and last.decision == "WAITING" and last.waits_for:
            task.depends_on = list(dict.fromkeys(task.depends_on + [w for w in last.waits_for
                                                                     if not self._reaches(w, task.id)]))
            task.attempts = max(0, task.attempts - 1)        # not this task's failure
            task.feedback.append(f"Paused until {', '.join(last.waits_for)} fix failures in other departments' files.")
            self.store.save_task(task)
            self.store.set_status(task, "backlog", reason=f"waits for {', '.join(last.waits_for)}")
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
        if self.prs.held(task.id):
            self.store.set_status(task, "blocked", actor="human", reason="on hold by the human (/hold)", gate="hold")
            return
        with self.merge_lock:
            self.gates.verify_for_integration(task, wt, attempt, risk)
            ok, conflict = self.git.sync_with_integration(wt)
            if not ok:
                self.store.x("INSERT INTO integrations(ts,task_id,branch,result,commit_sha,notes) VALUES(?,?,?,?,?,?)",
                             (time.time(), task.id, task.branch, "conflict", None, conflict))
                # not the owner's fault: resolve the conflict in place next round, then re-run gates only
                task.result["needs_sync"] = True
                task.attempts = max(0, task.attempts - 1)
                task.feedback.append(f"Integration moved while you were gated; conflicts in: {conflict}. "
                                     "Resolve them preserving both sides.")
                self.store.save_task(task)
                self.store.set_status(task, "assigned", reason="merge conflict: resolving in place")
                return
            cmd = self.policy.get("integration", {}).get("command")
            if cmd:
                cmd = self.layout.expand(cmd)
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
        self._complete_bundled(task, sha)
        self.prs.integrated(task, sha)
        for row in self.store.q("SELECT id FROM defects WHERE task_id=? AND status='fixed'", (task.id,)):
            self.prs.close_ticket(row["id"], "Fixed and verified by the QA gate; merged.")
        self.git.remove_worktree(task.id)
        self.push("integration")

    def push_branch(self, branch: str | None) -> None:
        if branch and self.policy.get("github", {}).get("push", True) and not subprocess.run(
                ["git", "remote", "get-url", "origin"], cwd=self.repo, capture_output=True).returncode:
            # push integration first: CI diffs the task branch against origin/integration, and the orchestrator's
            # register commits on local integration would otherwise look like the task's own changes
            subprocess.run(["git", "push", "-q", "origin", f"{self.git.int_ref}:refs/heads/{self.git.integration}"],
                           cwd=self.repo, capture_output=True, text=True)
            p = subprocess.run(["git", "push", "-q", "-f", "origin", f"refs/heads/{branch}:refs/heads/{branch}"],
                               cwd=self.repo, capture_output=True, text=True)
            self.store.event("push", None, "orchestrator", branches=[self.git.integration, branch], ok=p.returncode == 0,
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
            elif info.get("gate") == "question":
                if not self.control.open_questions(t.id):
                    self.store.set_status(t, "assigned", reason="the human answered; resuming")
            elif info.get("gate") == "hold":
                if not self.prs.held(t.id):
                    self.store.set_status(t, "review", reason="hold released")
                    wt = self.git.worktree(t.id, t.branch)
                    try:
                        self.integrate(t, wt, t.attempts, t.result.get("effective_risk", t.risk))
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

    @staticmethod
    def _paths_overlap(a: list[str], b: list[str]) -> bool:
        norm_ = lambda p: p.strip("/").rstrip("*").rstrip("/")  # noqa: E731
        for x in map(norm_, a):
            for y in map(norm_, b):
                if x and y and (x == y or x.startswith(y + "/") or y.startswith(x + "/")):
                    return True
        return False

    def _can_start(self, t: Task, running_tasks: list[Task]) -> bool:
        """Parallel by default; serialize only what would collide: same files (predicted `paths`) or, when paths
        are unknown, the per-department cap."""
        same = [r for r in running_tasks if r.department == t.department]
        if len(same) >= self.parallel_limits()[1]:
            return False
        mine = t.result.get("paths") or self._paths_from_text(t)
        loose = bool(self.ex.get("parallel_unknown_footprint", False))
        for r in same:
            theirs = r.result.get("paths") or self._paths_from_text(r)
            if mine and theirs:
                if self._paths_overlap(mine, theirs):
                    return False
            elif t.kind == "work" and r.kind == "work" and not loose:
                return False                    # unknown footprint in the same department: don't risk a conflict
        return True

    def _paths_from_text(self, t: Task) -> list[str]:
        """Predicted footprint for tasks without planned `paths`: file paths named in the title/description that
        the department may write (conflicts are still resolved in place if the guess is incomplete)."""
        toks = re.findall(r"[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-*]+)+", f"{t.title} {t.description}")
        out = [x.removeprefix("./").rstrip(".,;:)") for x in toks]
        d = self.registry.departments.get(t.department)
        return [x for x in dict.fromkeys(out) if d and self.perm.can_write(d.id, x.replace("*", "x"))][:30]

    def waiting_on_human(self) -> bool:
        return bool(self.store.q("SELECT 1 FROM approvals WHERE status='pending' LIMIT 1"))

    def probe_provider(self) -> bool:
        """One tiny call to the default provider: True when it answers (used to end a usage-limit pause early)."""
        from ..providers.base import AgentCall as _Call
        route = self.router.route("cheap", "work", 1, None)
        provider = self.provider if self.providers.fixed is not None else self.providers.get(self.router.provider)
        call = _Call(agent_id="probe", department="orchestrator", system_prompt="Reply with ok.",
                     prompt="Reply with the single word ok.", cwd=self.state_dir, model=route.model, fallback_model=None,
                     schema={"type": "object", "properties": {"ok": {"type": "string"}}, "required": ["ok"]},
                     tools=[], bash_allow=[], budget_usd=0, timeout_sec=90, purpose="quota_probe", task_id="probe",
                     log_path=None, sandbox_rw=None)
        res = provider.run(call)
        return bool(res.ok) and res.error_class != "quota"

    def parallel_limits(self) -> tuple[int, int]:
        """(max agents, max per department). "auto" sizes them to this machine: ~1 agent per CPU core, bounded by
        memory (each agent + its checks ~2.5 GB) and execution.max_parallel_cap; per department = half of that."""
        cached = getattr(self, "_par_limits", None)
        if cached:
            return cached
        total, per = self.ex.get("max_parallel", "auto"), self.ex.get("max_parallel_per_department", "auto")
        if str(total).lower() == "auto":
            cpus = int((os.cpu_count() or 2) * float(self.ex.get("agents_per_cpu", 1.0)))   # agents mostly wait on the API
            mem_gb = machine_memory_gb()
            by_mem = int(mem_gb / float(self.ex.get("memory_per_agent_gb", 2.5))) if mem_gb else cpus
            total = max(2, min(cpus, by_mem, int(self.ex.get("max_parallel_cap", 24))))
        total = int(total)
        per = max(2, total // 2) if str(per).lower() == "auto" else int(per)
        self._par_limits = (total, min(per, total))
        self.log(f"parallelism: {total} agents, {self._par_limits[1]} per department")
        return self._par_limits

    def machine_busy(self) -> str:
        """Why not to start another agent right now (overloaded machine), or ''."""
        if not self.ex.get("adaptive_parallelism", True):
            return ""
        cpus = os.cpu_count() or 1
        try:
            load = os.getloadavg()[0]
        except OSError:
            load = 0.0
        if load > cpus * float(self.ex.get("max_load_per_cpu", 1.5)):
            return f"load {load:.1f} on {cpus} CPUs"
        avail = machine_memory_gb(available=True)
        if avail is not None and avail < float(self.ex.get("min_free_memory_gb", 3)):
            return f"only {avail:.1f} GB memory free"
        return ""

    def _run_loop(self, milestone: str | None, max_tasks: int | None) -> None:
        parallel = self.parallel_limits()[0]
        wait_human = bool(self.ex.get("wait_for_human", True))
        started = 0
        running: dict[Future, str] = {}
        with ThreadPoolExecutor(max_workers=parallel) as pool:
            while True:
                self.close_delegated()
                self.prs.poll()
                self.resume_approved()
                self.watchdog.tick()
                paused, why = self.control.paused()
                busy = set(running.values())
                running_tasks = [x for x in (self.store.get_task(i) for i in busy) if x]
                in_scope = [t for t in self.ready() if not milestone or t.milestone in (milestone, None)]  # unscheduled work too
                ready = [] if paused else [t for t in in_scope if t.id not in busy]
                busy_why = self.machine_busy() if ready and running else ""
                if busy_why and self.store.kv_get("last_busy") != busy_why[:20]:
                    self.store.kv_set("last_busy", busy_why[:20])
                    self.store.event("throttled", None, "orchestrator", reason=busy_why)
                for t in ([] if busy_why else list(ready)):
                    if len(running) >= parallel or (max_tasks is not None and started >= max_tasks):
                        break
                    if not self._can_start(t, running_tasks):
                        continue
                    self.store.set_status(t, "assigned") if t.status == "backlog" else None
                    running[pool.submit(self.execute, self.store.get_task(t.id))] = t.id
                    running_tasks.append(t)
                    started += 1
                if not running:
                    more = bool(in_scope) and (max_tasks is None or started < max_tasks)
                    if paused and (more or self.waiting_on_human()) and wait_human:
                        time.sleep(5)                 # paused (by human or provider limit): wait, then resume
                        continue
                    if not more and wait_human and self.waiting_on_human() and \
                            (max_tasks is None or started < max_tasks):
                        time.sleep(5)                 # items wait on the human: their decision resumes work at once
                        continue
                    if not more or paused:
                        break                         # paused without waiting, or nothing left to start
                    continue
                done, _ = wait(list(running), timeout=10, return_when=FIRST_COMPLETED)
                for f in done:
                    tid = running.pop(f)
                    t = self.store.get_task(tid)
                    self.log(f"{tid} -> {t.status if t else '?'}")
                    if t and t.status == "failed":
                        self.notifier.send("failed", f"Task failed: {t.title}", f"{t.id} [{t.department}] after {t.attempts} attempts")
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
        prompt = prompts.render(prompts.PLAN_TAIL, self.layout, milestones=", ".join(milestones), departments=depts,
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
                                     priority=10 + i, depth=1, result={"paths": raw.get("paths") or []})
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
            raise RuntimeError(f"competitive-intelligence department not configured in {self.layout.cfg('departments.toml')}")
        label = label or time.strftime("%Y-%m-%d")
        return self.create_task(title=f"Competitive and open-source scan ({label})", department="competitive-intelligence",
                                kind="scout", agent="ci-director", stage="research", risk="low", complexity=3, priority=5,
                                description="Find competitors and similar open-source projects (GitHub and other sources), "
                                            "the features they have that we lack, and components we can reuse.",
                                acceptance=["LANDSCAPE.md lists relevant competitors/OSS projects with URLs, stars, license and activity",
                                            "GAPS.md ranks missing features with evidence URLs",
                                            "Each proposal cites sources and states license risk",
                                            "Nothing out of scope (PROJECT_SCOPE.md) is proposed"])

    # ------------------------------------------------------------- dynamic staffing
    def hire(self, d: Department, h: dict, by: str) -> Agent | None:
        """A lead adds a specialist at runtime (bounded). Persisted to the project's departments.toml."""
        import tomllib
        cap = int(self.policy.get("org", {}).get("max_hires_per_department", 3))
        hired = len(self.store.q("SELECT 1 FROM events WHERE type='hired' AND data LIKE ?", (f'%"department": "{d.id}"%',)))
        aid = re.sub(r"[^a-z0-9-]+", "-", h["id"].lower()).strip("-")[:40]
        if hired >= cap or not aid or aid in self.registry.agents:
            return None
        path = self.repo / self.layout.cfg("departments.toml")
        if path.exists():
            from ..orgdesign.designer import to_toml
            depts = tomllib.loads(path.read_text())["department"]
            for x in depts:
                if x["id"] == d.id:
                    x.setdefault("specialists", []).append({"id": aid, "title": h["title"][:80], "focus": h.get("focus", "")[:200]})
            text = to_toml(depts)
            path.write_text(text)
            self.git.commit_system_files({self.layout.cfg("departments.toml"): text}, f"chore(org): {d.id} hired {h['title']}")
        from dataclasses import replace
        from ..registry.names import assign_names
        name = assign_names([aid], {})[aid]
        taken = {a.name for a in self.registry.agents.values()}
        if name in taken:
            name = assign_names([aid + "-x"], {})[aid + "-x"]
        ag = Agent(aid, h["title"][:80], d.id, "specialist", h.get("focus", "")[:200], name=name)
        d.specialists.append(ag)
        self.registry.agents[aid] = ag
        self.store.kv_set("agent_names", json.dumps({**json.loads(self.store.kv_get("agent_names") or "{}"), aid: name}))
        self.store.event("hired", None, by, department=d.id, agent=aid, title=ag.title, name=name)
        self.notifier.send("org", f"{d.name} hired {ag.display}", h.get("focus", ""))
        return ag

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
            target = department or p["department"]
            src = self.layout.src if hasattr(self, "layout") else self.policy["project"]["source_root"]
            if not department and not self.perm.can_write(target, f"{src}/__probe__.py") and self.perm.default_owner:
                target = self.perm.default_owner      # proposer can't build it: the default code owner's lead decomposes
            t = self.create_task(actor=by, title=p["title"][:160], department=target, complexity=4,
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


def machine_memory_gb(available: bool = False) -> float | None:
    """Total (or currently available) RAM in GB from /proc/meminfo (Linux) or sysconf; None if unknown."""
    try:
        key = "MemAvailable:" if available else "MemTotal:"
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith(key):
                    return int(line.split()[1]) / 1024 / 1024
    except OSError:
        pass
    if available:
        return None
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1024 ** 3
    except (ValueError, OSError, AttributeError):
        return None


def _pid_alive(container_name: str) -> bool:
    m = re.match(r"orch(?:verify|db)(\d+)", container_name)
    if not m:
        return False
    try:
        os.kill(int(m.group(1)), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
