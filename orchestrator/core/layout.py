"""Repository layout: where the product, the orchestration history and the local runtime state live.

Split layout (default for new projects, policy `[project] org_root = ".ai-org"`):
    app/                 product only (`source_root`)
    .ai-org/spec/        PROJECT_*.md
    .ai-org/config/      departments.toml, policy.toml, skills/
    .ai-org/<history>/   departments/ tasks/ vision-board/ quality/ reviews/ shared/ integration/ monitoring/
Legacy layout (no `org_root` key): everything at the repo root, config under orchestration/.

Local state (state.db, logs/, worktrees/, run.log, run.pid, RELEASE_*.md) lives outside the repo in
$ORCH_HOME/projects/<slug>-<8 hex of sha1(abs repo path)>/ (ORCH_HOME defaults to ~/.orch). A legacy
<repo>/.orch/state.db keeps being used until `orch migrate-layout` moves it.

Tokens usable in departments.toml globs and policy commands:
    {src}  -> "app"                    {org}  -> ".ai-org/" or ""
    {spec} -> ".ai-org/spec/" or ""    {cfg}  -> ".ai-org/config/" or "orchestration/"
"""
from __future__ import annotations

import hashlib
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

PKG_CONFIG = Path(__file__).resolve().parent.parent / "config"

# Orchestration-history folders that live under org_root (relative names).
HISTORY_DIRS = ["departments", "tasks", "vision-board", "quality", "reviews", "shared", "integration", "monitoring"]
SPLIT_CFG = ".ai-org/config/policy.toml"
LEGACY_CFG = "orchestration/policy.toml"


@dataclass(frozen=True)
class Layout:
    src: str = "app"
    org_root: str = ".ai-org"          # "" = legacy (everything at the repo root)

    # -- construction --------------------------------------------------------------
    @classmethod
    def from_policy(cls, policy: dict) -> "Layout":
        proj = policy.get("project", {})
        return cls(str(proj.get("source_root", "project-source")).strip("/"),
                   str(proj.get("org_root", "")).strip("/"))

    @classmethod
    def legacy(cls, src: str = "project-source") -> "Layout":
        return cls(src, "")

    # -- prefixes --------------------------------------------------------------------
    @property
    def is_legacy(self) -> bool:
        return not self.org_root

    @property
    def org_prefix(self) -> str:
        return f"{self.org_root}/" if self.org_root else ""

    @property
    def spec_prefix(self) -> str:
        return f"{self.org_prefix}spec/" if self.org_root else ""

    @property
    def cfg_prefix(self) -> str:
        return f"{self.org_prefix}config/" if self.org_root else "orchestration/"

    def tokens(self) -> dict[str, str]:
        return {"src": self.src, "org": self.org_prefix, "spec": self.spec_prefix, "cfg": self.cfg_prefix}

    # -- helpers -----------------------------------------------------------------------
    def org(self, rel: str = "") -> str:
        return self.org_prefix + rel

    def spec(self, name: str = "") -> str:
        return self.spec_prefix + name

    def cfg(self, rel: str = "") -> str:
        return self.cfg_prefix + rel

    def source(self, rel: str = "") -> str:
        return f"{self.src}/{rel}" if rel else self.src

    def expand(self, text: str) -> str:
        """Replace {src} {org} {spec} {cfg} (other braces are left alone)."""
        for k, v in self.tokens().items():
            text = text.replace("{" + k + "}", v)
        return text

    @property
    def spec_where(self) -> str:
        return f"`{self.spec_prefix}`" if self.spec_prefix else "the repository root"

    # -- governance --------------------------------------------------------------------
    def readme_dirs(self) -> list[str]:
        """Folders that get a human/orchestrator-owned README.md in the split layout."""
        if self.is_legacy:
            return []
        o = self.org
        return ([self.src, self.org_root, o("spec"), o("config"), o("config/skills"), o("departments"), o("tasks")]
                + [o(f"tasks/{f}") for f in TASK_FOLDERS]
                + [o("vision-board"), o("quality")] + [o(f"quality/{q}") for q in QUALITY_DIRS]
                + [o("reviews"), o("shared")] + [o(f"shared/{s}") for s in SHARED_DIRS]
                + [o("integration"), o("monitoring")])

    def system_paths(self) -> list[str]:
        """Registers only the orchestrator writes (mirrors on the integration branch)."""
        o = self.org
        return [o("tasks/**"), o("vision-board/**"), o("quality/defects/**"), o("quality/traceability.md"),
                o("departments/*/HISTORY.md"), o("departments/*/BOARD.md"), o("departments/*/LESSONS.md"),
                o("shared/knowledge-base/MEMORY.md")]

    def protected(self) -> list[str]:
        """Paths no agent may ever write: config, governance, CI policy, system registers, folder READMEs."""
        o = self.org
        out = [self.cfg("**"), ".github/CODEOWNERS", ".github/workflows/orch-*.yml", ".github/scripts/**",
               o("vision-board/**"), o("tasks/**"), ".orch/**", o("departments/*/HISTORY.md"),
               o("departments/*/BOARD.md"), o("departments/*/LESSONS.md"), o("shared/knowledge-base/MEMORY.md"),
               o("quality/defects/**"), o("quality/traceability.md")]
        if not self.is_legacy:
            # only the top-level folder guides are human/orchestrator-owned; nested folder READMEs (e.g. an ADR index
            # in shared/approved-decisions/) belong to the department that owns that folder
            top = {self.src, self.org_root, o("spec"), o("departments"), o("vision-board"), o("quality"), o("reviews"),
                   o("shared"), o("integration"), o("monitoring")}
            out += [f"{d}/README.md" for d in self.readme_dirs() if d in top]
        return out


TASK_FOLDERS = ["backlog", "assigned", "in-progress", "blocked", "review", "rejected", "completed"]
QUALITY_DIRS = ["test-plans", "test-cases", "automated-tests", "test-reports", "defects", "release-gates"]
SHARED_DIRS = ["requirements", "contracts", "specifications", "approved-decisions", "knowledge-base", "interfaces"]


def policy_path(repo: Path) -> Path | None:
    """Detection order: .ai-org/config/policy.toml, then orchestration/policy.toml."""
    for rel in (SPLIT_CFG, LEGACY_CFG):
        if (Path(repo) / rel).exists():
            return Path(repo) / rel
    return None


def load_policy(repo: Path) -> dict:
    p = policy_path(repo)
    return tomllib.loads((p or PKG_CONFIG / "policy.toml").read_text())


def detect(repo: Path) -> Layout:
    return Layout.from_policy(load_policy(repo))


# -- local runtime state -------------------------------------------------------------------
def orch_home() -> Path:
    return Path(os.environ.get("ORCH_HOME") or Path.home() / ".orch").expanduser()


def project_id(repo: Path) -> str:
    repo = Path(repo).resolve()
    slug = re.sub(r"[^a-z0-9]+", "-", repo.name.lower()).strip("-")[:40] or "project"
    return f"{slug}-{hashlib.sha1(str(repo).encode()).hexdigest()[:8]}"


def home_state_dir(repo: Path) -> Path:
    return orch_home() / "projects" / project_id(repo)


def state_dir(repo: Path) -> Path:
    """<ORCH_HOME>/projects/<id>/, unless a legacy <repo>/.orch/state.db exists and the new place has none."""
    repo = Path(repo).resolve()
    new, old = home_state_dir(repo), repo / ".orch"
    if (old / "state.db").exists() and not (new / "state.db").exists():
        return old
    return new
