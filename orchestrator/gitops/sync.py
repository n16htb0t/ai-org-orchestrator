"""GitHub as the organization's public workspace. Agents never hold GitHub credentials: the orchestrator acts on
their behalf (authenticated `gh`), signing every post with the agent's name and role.

  Tickets   defects, cross-department requests, agent questions  -> Issues (labels: orch, dept:<id>, P0..P4, kind)
  Fixes     every task                                             -> PR dept/<dept>/<task> -> integration
  Talk      handoff summaries, gate decisions, replies           -> PR / issue comments
  Releases  human-approved release                                 -> tag + GitHub Release with generated notes
  Intake    issues you open with label `orch` (+ `dept:<id>`)      -> tasks
  Commands  comments by the owner on PRs/issues: /approve /changes <text> /hold /unhold /stop /retry
            /answer <text> /note <text>   (only the configured human handle is obeyed)

Everything degrades to a no-op when there is no GitHub remote or `[github] sync = false`."""
from __future__ import annotations

import json
import shutil
import subprocess
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..core.engine import Orchestrator
    from ..core.models import Task

COMMANDS = ("/approve", "/changes", "/hold", "/unhold", "/stop", "/retry", "/answer", "/note")


class GitHubSync:
    def __init__(self, orch: "Orchestrator"):
        self.o = orch
        cfg = orch.policy.get("github", {})
        self.enabled = bool(cfg.get("sync", True)) and bool(shutil.which("gh"))
        self.poll_every = float(cfg.get("poll_sec", 30))
        self._repo: str | None = None
        self._last_poll = 0.0

    # -- plumbing -------------------------------------------------------------------
    def repo(self) -> str | None:
        if self._repo is None:
            url = self.o.store.kv_get("github_url") or ""
            self._repo = url.rstrip("/").split("github.com/")[-1] if "github.com/" in url else ""
        return self._repo or None

    def active(self) -> bool:
        return self.enabled and bool(self.repo())

    def gh(self, *args: str, input_: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(["gh", *args], cwd=self.o.repo, capture_output=True, text=True, input=input_, timeout=60)

    def api(self, method: str, path: str, body: dict | None = None) -> dict | list | None:
        args = ["api", "-X", method, f"repos/{self.repo()}/{path}", "-H", "Accept: application/vnd.github+json"]
        p = self.gh(*args, "--input", "-", input_=json.dumps(body)) if body is not None else self.gh(*args)
        if p.returncode != 0:
            self.o.store.event("github_error", None, "orchestrator", path=path, error=(p.stderr or p.stdout)[-300:])
            return None
        try:
            return json.loads(p.stdout) if p.stdout.strip() else {}
        except json.JSONDecodeError:
            return None

    def sign(self, agent_id: str | None, text: str) -> str:
        who = self.o.registry.display(agent_id) if agent_id and not str(agent_id).startswith("human") else (agent_id or "orchestrator")
        return f"**{who}**\n\n{text}\n\n<sub>posted by the orchestrator on behalf of {who}</sub>"

    def owner_login(self) -> str:
        return (self.o.human.get("handle") or "").lstrip("@").lower()

    # -- PRs -------------------------------------------------------------------------
    def open_pr(self, task: "Task") -> str | None:
        if not self.active() or task.result.get("pr"):
            return task.result.get("pr")
        acc = "\n".join(f"- [ ] {a}" for a in task.acceptance)
        body = (f"**Task** `{task.id}` · {self.o.registry.dept(task.department).name} · owner "
                f"**{self.o.registry.display(task.agent)}** · milestone {task.milestone or '-'} · risk "
                f"{task.result.get('effective_risk', task.risk)}\n\n{task.description[:2500]}\n\n### Acceptance\n{acc}\n\n"
                f"### Handoff\n{task.result.get('summary', '')[:2500]}\n\n---\nQuality gates post their decisions below. "
                f"Owner commands (comment): `/approve` `/changes <text>` `/hold` `/unhold` `/stop` `/note <text>`.")
        res = self.api("POST", "pulls", {"title": f"[{task.department}] {task.id}: {task.title}"[:250],
                                         "head": task.branch, "base": self.o.git.integration, "body": body})
        if not res or "html_url" not in res:
            return None
        task.result["pr"] = res["html_url"]
        task.result["pr_number"] = res["number"]
        self.o.store.save_task(task)
        self.label(res["number"], ["orch", f"dept:{task.department}"])
        self.o.store.event("pr_opened", task.id, task.agent or "orchestrator", url=res["html_url"])
        return res["html_url"]

    def comment(self, number: int | None, agent_id: str | None, text: str) -> None:
        if self.active() and number:
            self.api("POST", f"issues/{number}/comments", {"body": self.sign(agent_id, text)[:60000]})

    def label(self, number: int, labels: list[str]) -> None:
        if self.active():
            self.api("POST", f"issues/{number}/labels", {"labels": labels})

    def close(self, task: "Task", why: str) -> None:
        n = task.result.get("pr_number") if task else None
        if self.active() and n:
            self.comment(n, None, why)
            self.api("PATCH", f"pulls/{n}", {"state": "closed"})

    def gate_posted(self, task: "Task", gate: str, decision: str, reviewer: str, notes: str, issues: list[dict]) -> None:
        n = task.result.get("pr_number")
        if not n:
            return
        lines = "\n".join(f"- **{i.get('severity')}** {i.get('title')}: {str(i.get('detail', ''))[:300]}" for i in issues[:10])
        self.comment(n, reviewer, f"**{gate} gate → {decision}**\n\n{notes[:3000]}\n\n{lines}")

    def integrated(self, task: "Task", sha: str) -> None:
        n = task.result.get("pr_number")
        if n:
            self.comment(n, None, f"Integrated into `{self.o.git.integration}` at `{sha[:10]}` after all required gates passed.")

    # -- issues ----------------------------------------------------------------------
    def ticket(self, kind: str, title: str, body: str, department: str, agent_id: str | None,
               severity: str | None = None, ref: str | None = None) -> int | None:
        """Open an issue for a defect / request / question; returns the issue number."""
        if not self.active():
            return None
        labels = ["orch", kind, f"dept:{department}"] + ([severity] if severity else [])
        res = self.api("POST", "issues", {"title": title[:250], "body": self.sign(agent_id, body)[:60000], "labels": labels})
        if res and "number" in res:
            if ref:
                self.o.store.kv_set(f"issue:{ref}", str(res["number"]))
            self.o.store.event("issue_opened", None, agent_id or "orchestrator", number=res["number"], kind=kind, ref=ref)
            return res["number"]
        return None

    def close_ticket(self, ref: str, text: str, agent_id: str | None = None) -> None:
        n = self.o.store.kv_get(f"issue:{ref}")
        if self.active() and n:
            self.comment(int(n), agent_id, text)
            self.api("PATCH", f"issues/{n}", {"state": "closed"})

    # -- releases --------------------------------------------------------------------
    def release(self, sha: str, version: str | None = None) -> str | None:
        """Tag main and publish a GitHub Release with notes generated from tasks merged since the last release."""
        last = float(self.o.store.kv_get("last_release_ts") or 0)
        done = [t for t in self.o.store.tasks(status="completed") if t.updated_at > last and t.kind in ("work", "discovery")]
        n = int(self.o.store.kv_get("release_count") or 0) + 1
        version = version or f"v0.{n}.0"
        notes = [f"## {version}", ""]
        by_dept: dict[str, list] = {}
        for t in done:
            by_dept.setdefault(self.o.registry.dept(t.department).name if t.department in self.o.registry.departments
                               else t.department, []).append(t)
        for dname, ts in sorted(by_dept.items()):
            notes.append(f"### {dname}")
            notes += [f"- {t.title} ({t.id}{', ' + ', '.join(t.requirements[:4]) if t.requirements else ''})" for t in ts]
            notes.append("")
        open_def = self.o.store.q("SELECT severity, title FROM defects WHERE status='open'")
        if open_def:
            notes += ["### Known issues"] + [f"- {d['severity']} {d['title']}" for d in open_def[:20]]
        self.o.git.run("tag", "-a", version, sha, "-m", f"release {version}")
        url = None
        if self.active():
            subprocess.run(["git", "push", "-q", "origin", version], cwd=self.o.repo, capture_output=True)
            res = self.api("POST", "releases", {"tag_name": version, "name": version, "body": "\n".join(notes)[:100000]})
            url = res.get("html_url") if isinstance(res, dict) else None
        self.o.store.kv_set("last_release_ts", str(time.time()))
        self.o.store.kv_set("release_count", str(n))
        self.o.store.event("release", None, "human", version=version, sha=sha, url=url)
        self.o.state_dir.mkdir(parents=True, exist_ok=True)
        (self.o.state_dir / f"RELEASE_{version}.md").write_text("\n".join(notes))
        return url or version

    # -- inbound: owner commands + issue intake -------------------------------------------
    def poll(self, force: bool = False) -> int:
        """Read new owner comments on orch PRs/issues and new `orch` issues. Returns commands applied."""
        if not self.active() or (not force and time.time() - self._last_poll < self.poll_every):
            return 0
        self._last_poll = time.time()
        since = self.o.store.kv_get("gh_since") or "2000-01-01T00:00:00Z"
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        applied = 0
        comments = self.api("GET", f"issues/comments?since={since}&per_page=100") or []
        owner = self.owner_login()
        for c in comments if isinstance(comments, list) else []:
            login = (c.get("user") or {}).get("login", "").lower()
            human = self.o.human_by(login) if login else None
            body = (c.get("body") or "").strip()
            if not human or not body.startswith(COMMANDS) or self.o.store.kv_get(f"ghc:{c['id']}"):
                continue
            self.o.store.kv_set(f"ghc:{c['id']}", "1")
            num = int(c["issue_url"].rsplit("/", 1)[-1])
            action = body.split()[0].lstrip("/")
            if not self.o.can(login, action):
                self.comment(num, None, f"@{login} is not allowed to `/{action}` (roles: {', '.join(human['roles'])}).")
                continue
            applied += self.apply_command(num, body, human)
        issues = self.api("GET", f"issues?labels=orch&state=open&since={since}&per_page=50") or []
        for i in issues if isinstance(issues, list) else []:
            author = (i.get("user") or {}).get("login", "").lower()
            if "pull_request" in i or not (author == owner or self.o.can(author, "task")):
                continue
            labels = [l["name"] for l in i.get("labels", [])]
            if any(l in labels for l in ("defect", "request", "question")) or self.o.store.kv_get(f"intake:{i['number']}"):
                continue
            dept = next((l.split(":", 1)[1] for l in labels if l.startswith("dept:")), "project-management")
            if dept not in self.o.registry.departments:
                dept = "project-management"
            t = self.o.create_task(actor="human:github", title=i["title"][:160], department=dept,
                                   description=(i.get("body") or "")[:4000] + f"\n\n(From GitHub issue #{i['number']})",
                                   stage="development", risk="medium",
                                   acceptance=[f"Resolves GitHub issue #{i['number']}"])
            self.o.store.kv_set(f"intake:{i['number']}", t.id if t else "dup")
            if t:
                self.comment(i["number"], None, f"Accepted as task `{t.id}` for {self.o.registry.dept(dept).name}.")
                applied += 1
        self.o.store.kv_set("gh_since", now_iso)
        return applied

    def task_for_number(self, num: int):
        for t in self.o.store.tasks():
            if t.result.get("pr_number") == num:
                return t
        return None

    def apply_command(self, num: int, body: str, human: dict | None = None) -> int:
        cmd, _, arg = body.partition(" ")
        arg = arg.strip()
        who = f"human:{(human or self.o.humans[0])['name']}"
        hc = self.o.control
        # questions are tracked as approvals; an /answer on their issue answers them
        if cmd == "/answer":
            for a in self.o.store.q("SELECT id, detail FROM approvals WHERE kind='question' AND status='pending'"):
                if self.o.store.kv_get(f"issue:{a['id']}") == str(num):
                    hc.answer(a["id"], arg, who)
                    return 1
            return 0
        t = self.task_for_number(num)
        if not t:
            return 0
        pending = self.o.store.q("SELECT id FROM approvals WHERE kind='gate' AND subject=? AND status='pending'",
                                 (f"{t.id}#{t.attempts}",))
        if cmd == "/approve":
            if pending:
                self.o.store.decide_approval(pending[0]["id"], True, who, "approved on GitHub")
            self.o.store.kv_set(f"hold:{t.id}", "0")
        elif cmd == "/changes":
            if pending:
                self.o.store.decide_approval(pending[0]["id"], False, who, arg or "changes requested on GitHub")
            else:
                hc.note(t.id, arg or "Changes requested on GitHub.", who, restart=True)
        elif cmd == "/hold":
            self.o.store.kv_set(f"hold:{t.id}", "1")
        elif cmd == "/unhold":
            self.o.store.kv_set(f"hold:{t.id}", "0")
        elif cmd == "/stop":
            hc.stop(t.id, who)
        elif cmd == "/retry":
            hc.retry(t.id, who)
        elif cmd == "/note":
            hc.note(t.id, arg, who)
        else:
            return 0
        self.o.store.event("github_command", t.id, who, command=cmd, arg=arg[:200])
        self.comment(num, None, f"Command `{cmd}` from {who.removeprefix('human:')} applied.")
        return 1

    def ci_status(self, sha: str, timeout_sec: float, poll_sec: float = 20) -> tuple[str, str]:
        """Wait for GitHub check runs on `sha`. Returns (PASS|FAIL|SKIPPED, details). SKIPPED = no checks reported."""
        if not self.active():
            return "SKIPPED", "no GitHub remote"
        started = time.time()
        deadline, seen = started + timeout_sec, False
        grace = float(self.o.policy.get("github", {}).get("ci_start_grace_sec", 180))
        while True:
            res = self.api("GET", f"commits/{sha}/check-runs?per_page=100") or {}
            runs = res.get("check_runs", []) if isinstance(res, dict) else []
            seen = seen or bool(runs)
            pending = [r for r in runs if r.get("status") != "completed"]
            if runs and not pending:
                bad = [r for r in runs if r.get("conclusion") not in ("success", "neutral", "skipped")]
                if not bad:
                    return "PASS", ", ".join(f"{r['name']}: {r['conclusion']}" for r in runs)
                return "FAIL", self._failure_details(bad)
            if not seen and time.time() > started + grace:
                runs_started = self.api("GET", f"actions/runs?head_sha={sha}&per_page=5") or {}
                if not (isinstance(runs_started, dict) and runs_started.get("total_count")):
                    return "SKIPPED", (f"no CI run started for {sha[:10]} within {int(grace)}s — check that GitHub "
                                       "Actions can run for this repo (billing/limits) and that workflows trigger on dept/**")
            if time.time() > deadline:
                return ("FAIL", "CI still running at timeout: " + ", ".join(r["name"] for r in pending)) if seen \
                    else ("SKIPPED", "no CI checks reported for this commit")
            time.sleep(poll_sec)

    def _failure_details(self, bad: list[dict]) -> str:
        out = []
        for r in bad[:4]:
            out.append(f"{r['name']}: {r.get('conclusion')} — {(r.get('output') or {}).get('summary') or ''}"[:400])
            run_id = None
            m = (r.get("details_url") or "").split("/runs/")
            if len(m) > 1:
                run_id = m[1].split("/")[0]
            if run_id:
                p = self.gh("run", "view", run_id, "--log-failed", "-R", self.repo())
                if p.returncode == 0:
                    out.append(p.stdout[-2500:])
        return "\n".join(out)

    def held(self, task_id: str) -> bool:
        return self.o.store.kv_get(f"hold:{task_id}") == "1"
