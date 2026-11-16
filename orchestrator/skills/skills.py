"""User-provided skills (Claude-Code-compatible SKILL.md files) assigned to departments or agents.

Layout in the org repo:   <cfg>/skills/<name>/SKILL.md   (or <cfg>/skills/<name>.md); <cfg> = .ai-org/config/
                          (legacy: orchestration/)
Front matter:             ---\nname: fastapi-patterns\ndescription: when to use it\n---\n<instructions>
Assignment:               departments.toml  -> department `skills = [...]` or specialist `skills = [...]`
                          policy.toml [skills] global = [...]
Agents see a short index (name, description, path) and Read the full file only when relevant — like Claude Code's
progressive disclosure — so skills cost almost nothing until used. Works with any provider."""
from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Skill:
    name: str
    description: str
    path: str      # repo-relative


def parse(path: Path, root: Path) -> Skill | None:
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return None
    m = re.match(r"^---\s*\n(.*?)\n---", text, re.S)
    meta = {}
    if m:
        for line in m.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip().strip('"')
    name = meta.get("name") or (path.parent.name if path.name == "SKILL.md" else path.stem)
    desc = meta.get("description") or next((l.strip("# ").strip() for l in text[m.end() if m else 0:].splitlines() if l.strip()), "")
    return Skill(name, desc[:300], str(path.relative_to(root)))


class Skills:
    def __init__(self, repo: Path, policy: dict, registry):
        self.repo = repo
        from ..core.layout import Layout
        self.dir = repo / Layout.from_policy(policy).cfg("skills")
        self.global_ = policy.get("skills", {}).get("global", [])
        self.registry = registry

    def all(self) -> dict[str, Skill]:
        out = {}
        if self.dir.exists():
            for p in sorted(list(self.dir.glob("*/SKILL.md")) + list(self.dir.glob("*.md"))):
                if p.name.upper() in ("THIRD_PARTY_NOTICES.MD", "README.MD", "LICENSE.MD"):
                    continue
                s = parse(p, self.repo)
                if s:
                    out[s.name] = s
        return out

    def for_agent(self, agent, dept) -> list[Skill]:
        names = list(dict.fromkeys([*self.global_, *getattr(dept, "skills", []), *getattr(agent, "skills", [])]))
        have = self.all()
        return [have[n] for n in names if n in have]

    def render(self, agent, dept) -> str:
        sk = self.for_agent(agent, dept)
        if not sk:
            return ""
        return ("Skills available to you (Read the file when the task touches its topic):\n" +
                "\n".join(f"- {s.name}: {s.description} -> {s.path}" for s in sk))

    def add(self, source: str) -> Skill:
        """Install a skill from a SKILL.md file or a skill directory (e.g. ~/.claude/skills/<name>)."""
        src = Path(source).expanduser()
        self.dir.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            if not (src / "SKILL.md").exists():
                raise FileNotFoundError(f"{src}/SKILL.md not found")
            dest = self.dir / src.name
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(src, dest, ignore=shutil.ignore_patterns(".git", "node_modules", "__pycache__"))
            s = parse(dest / "SKILL.md", self.repo)
        else:
            dest = self.dir / (src.parent.name + ".md" if src.name == "SKILL.md" else src.name)
            shutil.copy(src, dest)
            s = parse(dest, self.repo)
        assert s
        return s
