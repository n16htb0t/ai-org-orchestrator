"""Git operations: per-task branches + worktrees, change detection, gated integration."""
from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path

ORCH_IDENTITY = ["-c", "user.name=AI Orchestrator", "-c", "user.email=orchestrator@localhost"]


class GitError(RuntimeError):
    pass


class Git:
    def __init__(self, repo: Path, main: str = "main", integration: str = "integration", wt_root: Path | None = None):
        self.repo = Path(repo)
        self.main = main
        self.integration = integration
        self.int_ref = f"refs/heads/{integration}"
        self.lock = threading.RLock()   # serialize ref-mutating operations on the shared repo
        self.wt_root = Path(wt_root) if wt_root else self.repo / ".orch" / "worktrees"

    def run(self, *args: str, cwd: Path | None = None, check: bool = True, identity: str | None = None) -> str:
        ident = ["-c", f"user.name={identity}", "-c", "user.email=agents@localhost"] if identity else ORCH_IDENTITY
        p = subprocess.run(["git", *ident, *args], cwd=cwd or self.repo, capture_output=True, text=True)
        if check and p.returncode != 0:
            raise GitError(f"git {' '.join(args)}: {p.stderr.strip() or p.stdout.strip()}")
        return p.stdout.strip()

    # -- setup -----------------------------------------------------------------
    def init(self) -> None:
        if not (self.repo / ".git").exists():
            self.run("init", "-q", "-b", self.main)
        self.run("add", "-A")
        if self.run("status", "--porcelain"):
            self.run("commit", "-q", "-m", "chore: scaffold AI organization")
        if not self.branch_exists(self.integration):
            self.run("branch", self.integration, self.main)

    def branch_exists(self, name: str) -> bool:
        return subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{name}"],
                              cwd=self.repo, capture_output=True).returncode == 0

    def sha(self, ref: str, cwd: Path | None = None) -> str:
        if ref in (self.main, self.integration):
            ref = f"refs/heads/{ref}"
        return self.run("rev-parse", "--verify", ref, cwd=cwd)

    # -- task worktrees --------------------------------------------------------
    def worktree(self, task_id: str, branch: str) -> Path:
        path = self.wt_root / task_id
        with self.lock:
            if path.exists() and (path / ".git").exists():
                return path
            if path.exists():
                shutil.rmtree(path)
            self.run("worktree", "prune")
            path.parent.mkdir(parents=True, exist_ok=True)
            if self.branch_exists(branch):
                self.run("worktree", "add", "-q", str(path), branch)
            else:
                self.run("worktree", "add", "-q", "-b", branch, str(path), self.int_ref)
        return path

    def remove_worktree(self, task_id: str) -> None:
        path = self.wt_root / task_id
        with self.lock:
            if path.exists():
                self.run("worktree", "remove", "--force", str(path), check=False)
            self.run("worktree", "prune", check=False)

    def changed_paths(self, wt: Path) -> list[str]:
        """Uncommitted changes in the worktree (tracked + untracked), relative paths."""
        p = subprocess.run(["git", "status", "--porcelain", "-z", "-uall", "--no-renames"], cwd=wt,
                           capture_output=True, text=True, check=True)
        paths = [entry[3:] for entry in p.stdout.split("\0") if len(entry) > 3]
        return sorted(set(paths))

    def branch_diff_paths(self, branch: str, base: str | None = None) -> list[str]:
        base = base or self.int_ref
        out = self.run("diff", "--name-only", f"{base}...{branch}", "--")
        return [l for l in out.splitlines() if l]

    def revert_paths(self, wt: Path, paths: list[str]) -> None:
        """Discard changes to the given paths (restore tracked, delete untracked)."""
        for p in paths:
            tracked = subprocess.run(["git", "ls-files", "--error-unmatch", p], cwd=wt, capture_output=True).returncode == 0
            if tracked:
                self.run("checkout", "HEAD", "--", p, cwd=wt, check=False)
            else:
                f = wt / p
                if f.is_file() or f.is_symlink():
                    f.unlink()
                elif f.is_dir():
                    shutil.rmtree(f)

    def commit_all(self, wt: Path, message: str, identity: str) -> str | None:
        self.run("add", "-A", cwd=wt)
        if not self.run("diff", "--cached", "--name-only", cwd=wt):
            return None
        self.run("commit", "-q", "--no-verify", "-m", message, cwd=wt, identity=identity)
        return self.sha("HEAD", cwd=wt)

    def sync_with_integration(self, wt: Path) -> tuple[bool, str]:
        """Merge latest integration into the task branch. Returns (ok, conflict_info)."""
        p = subprocess.run(["git", *ORCH_IDENTITY, "merge", "--no-edit", "-q", self.int_ref],
                           cwd=wt, capture_output=True, text=True)
        if p.returncode == 0:
            return True, ""
        files = self.run("diff", "--name-only", "--diff-filter=U", cwd=wt, check=False)
        self.run("merge", "--abort", cwd=wt, check=False)
        return False, files or p.stderr[-500:]

    def merge_keep_conflicts(self, wt: Path) -> tuple[bool, str]:
        """Merge integration into the task branch, leaving conflict markers in place for the agent to resolve."""
        p = subprocess.run(["git", *ORCH_IDENTITY, "merge", "--no-edit", "-q", self.int_ref],
                           cwd=wt, capture_output=True, text=True)
        if p.returncode == 0:
            return True, ""
        files = self.run("diff", "--name-only", "--diff-filter=U", cwd=wt, check=False)
        if not files:      # failed for another reason (dirty tree etc.)
            self.run("merge", "--abort", cwd=wt, check=False)
            return False, p.stderr[-300:]
        return False, " ".join(files.split())

    def unresolved(self, wt: Path) -> list[str]:
        out = self.run("diff", "--name-only", "--diff-filter=U", cwd=wt, check=False).split()
        marked = []
        for f in self.run("diff", "--name-only", "HEAD", cwd=wt, check=False).split():
            fp = wt / f
            try:
                if fp.is_file() and "<<<<<<< " in fp.read_text(errors="ignore"):
                    marked.append(f)
            except OSError:
                pass
        return sorted(set(out) | set(marked))

    def ff_integration(self, sha: str) -> None:
        """Fast-forward the integration branch to an already-tested merge commit."""
        with self.lock:
            cur = self.sha(self.int_ref)
            base = self.run("merge-base", cur, sha)
            if base != cur:
                raise GitError("integration moved; candidate is not a fast-forward")
            self.run("update-ref", f"refs/heads/{self.integration}", sha, cur)
            self._refresh_checkout(self.integration)

    def _refresh_checkout(self, branch: str) -> None:
        # keep the primary checkout's working tree in sync if it has the branch checked out
        head = self.run("rev-parse", "--abbrev-ref", "HEAD", check=False)
        if head == branch:
            self.run("reset", "-q", "--hard", f"refs/heads/{branch}", "--", check=False)

    def commit_system_files(self, files: dict[str, str], message: str) -> str | None:
        """Write orchestrator-owned files (tasks mirror, vision board, status) directly onto integration."""
        with self.lock:
            wt = self.worktree("_system", f"orch/system")
            self.run("checkout", "-q", "orch/system", cwd=wt, check=False)
            self.run("reset", "-q", "--hard", self.int_ref, "--", cwd=wt)
            for rel, content in files.items():
                f = wt / rel
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(content)
            sha = self.commit_all(wt, message, "AI Orchestrator")
            if sha:
                self.ff_integration(sha)
            return sha

    def promote(self, src: str, dst: str) -> str:
        """Merge src into dst (used for human-approved releases integration -> main)."""
        with self.lock:
            wt = self.worktree("_release", "orch/release")
            self.run("checkout", "-q", "--detach", f"refs/heads/{dst}", cwd=wt)
            self.run("merge", "--no-ff", "-q", "-m", f"release: merge {src} into {dst}", f"refs/heads/{src}", cwd=wt)
            sha = self.sha("HEAD", cwd=wt)
            self.run("update-ref", f"refs/heads/{dst}", sha)
            self._refresh_checkout(dst)
            return sha
