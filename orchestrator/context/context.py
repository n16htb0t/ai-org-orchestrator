"""Task-specific context selection. Agents get the task, contracts, dependency summaries and pointers to the
most relevant documents with short excerpts — never the full project history. They Read further on demand."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from ..core.models import Task
from ..state.store import Store

DOC_GLOBS = ["{spec}PROJECT_*.md", "{org}shared/**/*.md", "{org}shared/**/*.yaml", "{org}shared/**/*.yml",
             "{org}shared/**/*.json", "{org}vision-board/DECISIONS.md", "{org}departments/*/README.md",
             "{org}departments/**/*.md"]
STOP = set("the and for with that this from into will must should have been are not you your each when then than "
           "also only shall can use used using all any per via".split())


def tokenize(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9_]{4,}", text.lower()) if w not in STOP}


class ContextBuilder:
    def __init__(self, store: Store, policy: dict):
        from ..core.layout import Layout
        self.store = store
        self.layout = Layout.from_policy(policy)
        c = policy["context"]
        self.max_chars = int(c["max_context_chars"])
        self.max_summary = int(c["max_summary_chars"])
        self.excerpt = int(c["max_doc_excerpt_chars"])
        self.hits = 0
        self.misses = 0

    def _docs(self, root: Path) -> list[Path]:
        seen, out = set(), []
        for g in DOC_GLOBS:
            for p in sorted(root.glob(self.layout.expand(g))):
                if p.is_file() and p not in seen and ".orch" not in p.parts and p.stat().st_size < 400_000:
                    seen.add(p); out.append(p)
        return out

    def _index(self, p: Path, root: Path) -> tuple[set[str], str]:
        """Cached (by content hash) token set + excerpt for a doc."""
        raw = p.read_bytes()
        h = hashlib.sha1(raw).hexdigest()[:16]
        key = f"ctx:{h}"                      # content-addressed: identical docs across worktrees share one entry
        cached = self.store.kv_get(key)
        if cached is not None:
            self.hits += 1
            d = json.loads(cached)
            return set(d["t"]), d["e"]
        self.misses += 1
        text = raw.decode("utf-8", "replace")
        lines = [l for l in text.splitlines() if l.strip()]
        excerpt = "\n".join(lines[:40])[: self.excerpt]
        toks = tokenize(text[:60_000])
        self.store.kv_set(key, json.dumps({"t": sorted(toks), "e": excerpt}))
        return toks, excerpt

    def relevant_docs(self, task: Task, root: Path, k: int = 6) -> list[tuple[str, str]]:
        q = tokenize(f"{task.title} {task.description} {' '.join(task.acceptance)} {task.department}")
        scored = []
        for p in self._docs(root):
            toks, excerpt = self._index(p, root)
            rel = str(p.relative_to(root))
            s = len(q & toks) / (1 + len(toks) ** 0.5)
            if rel.startswith(tuple(self.layout.spec(n) for n in ("PROJECT_VISION", "PROJECT_REQUIREMENTS", "PROJECT_ARCHITECTURE"))):
                s += 0.3
            if rel.startswith(self.layout.org(f"departments/{task.department}/")):
                s += 0.5
            scored.append((s, rel, excerpt))
        scored.sort(key=lambda t: -t[0])
        return [(rel, ex) for s, rel, ex in scored[:k] if s > 0]

    def dependency_summaries(self, task: Task) -> list[str]:
        out = []
        for dep_id in task.depends_on:
            dep = self.store.get_task(dep_id)
            if dep:
                summ = (dep.result or {}).get("summary", "")[: self.max_summary // 2]
                out.append(f"- {dep.id} [{dep.department}] {dep.title}: {summ}")
        if task.parent_id:
            parent = self.store.get_task(task.parent_id)
            if parent:
                out.insert(0, f"- parent {parent.id} [{parent.department}] {parent.title}: {parent.description[:400]}")
        return out

    def build(self, task: Task, root: Path, write_globs: list[str]) -> str:
        parts = [f"# TASK {task.id}: {task.title}",
                 f"Department: {task.department} | Stage: {task.stage} | Risk: {task.risk} | Milestone: {task.milestone or '-'}",
                 "", task.description.strip()]
        if task.acceptance:
            parts += ["", "## Acceptance criteria (all must hold)"] + [f"- {a}" for a in task.acceptance]
        if task.requirements:
            parts += ["", "## Requirements traced", ", ".join(task.requirements)]
        if task.feedback:
            parts += ["", "## FEEDBACK FROM PREVIOUS ATTEMPTS (address every point)"] + [f"- {f[:1200]}" for f in task.feedback[-4:]]
        deps = self.dependency_summaries(task)
        if deps:
            parts += ["", "## Completed upstream work (summaries)"] + deps
        parts += ["", "## You may write ONLY these paths (anything else is auto-reverted and rejected)"] + [f"- {g}" for g in write_globs]
        if write_globs:
            parts.append("- EXCEPT orchestrator-written files: HISTORY.md, BOARD.md, LESSONS.md in department folders, "
                         "tasks/, vision-board/, quality/defects/, quality/traceability.md, knowledge-base MEMORY.md")
        docs = self.relevant_docs(task, root)
        if docs:
            parts += ["", "## Relevant documents (Read the full file when needed)"]
            for rel, ex in docs:
                parts += [f"### {rel}", ex, ""]
        text = "\n".join(parts)
        if len(text) > self.max_chars:
            text = text[: self.max_chars] + "\n…[context truncated; Read files directly]"
        return text
