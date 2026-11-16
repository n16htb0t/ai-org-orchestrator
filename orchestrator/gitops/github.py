"""GitHub integration through the `gh` CLI. Every action is verified; failures are reported, never assumed."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path


class GitHub:
    def __init__(self, repo_dir: Path):
        self.repo_dir = repo_dir
        self.gh = shutil.which("gh")

    def _gh(self, *args: str, input_: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([self.gh, *args], cwd=self.repo_dir, capture_output=True, text=True, input=input_)

    def available(self) -> tuple[bool, str]:
        if not self.gh:
            return False, "gh CLI not installed"
        p = self._gh("auth", "status")
        return (p.returncode == 0, (p.stdout + p.stderr).strip()[:300])

    def login(self) -> str | None:
        p = self._gh("api", "user", "--jq", ".login")
        return p.stdout.strip() if p.returncode == 0 else None

    def create_repo(self, name: str, private: bool = True, description: str = "") -> dict:
        ok, msg = self.available()
        if not ok:
            return {"ok": False, "error": msg}
        login = self.login()
        view = self._gh("repo", "view", f"{login}/{name}", "--json", "url")
        if view.returncode == 0:
            url = json.loads(view.stdout)["url"]
            self._ensure_remote(url)
            return {"ok": True, "url": url, "existed": True}
        p = self._gh("repo", "create", name, "--private" if private else "--public",
                     "--description", description[:300] or "AI organization repository", "--source", ".",
                     "--remote", "origin")
        if p.returncode != 0:
            return {"ok": False, "error": p.stderr.strip()[:500]}
        view = self._gh("repo", "view", f"{login}/{name}", "--json", "url")
        return {"ok": view.returncode == 0, "url": json.loads(view.stdout)["url"] if view.returncode == 0 else None}

    def _ensure_remote(self, url: str) -> None:
        r = subprocess.run(["git", "remote", "get-url", "origin"], cwd=self.repo_dir, capture_output=True, text=True)
        if r.returncode != 0:
            subprocess.run(["git", "remote", "add", "origin", url + ".git"], cwd=self.repo_dir)

    def push(self, *branches: str) -> dict:
        p = subprocess.run(["git", "push", "-q", "-u", "origin", *branches], cwd=self.repo_dir, capture_output=True, text=True)
        return {"ok": p.returncode == 0, "error": p.stderr.strip()[-500:] if p.returncode else None}

    def protect(self, owner_repo: str, branch: str, checks: list[str]) -> dict:
        body = {
            "required_status_checks": {"strict": True, "contexts": checks},
            "enforce_admins": False,
            "required_pull_request_reviews": {"required_approving_review_count": 0, "require_code_owner_reviews": True},
            "restrictions": None, "allow_force_pushes": False, "allow_deletions": False,
        }
        p = self._gh("api", "-X", "PUT", f"repos/{owner_repo}/branches/{branch}/protection",
                     "-H", "Accept: application/vnd.github+json", "--input", "-", input_=json.dumps(body))
        if p.returncode != 0:
            return {"ok": False, "error": (p.stdout + p.stderr).strip()[:400]}
        return {"ok": True}

    def open_pr(self, head: str, base: str, title: str, body: str) -> dict:
        p = self._gh("pr", "create", "--head", head, "--base", base, "--title", title, "--body", body)
        return {"ok": p.returncode == 0, "url": p.stdout.strip(), "error": p.stderr.strip()[:300] or None}
