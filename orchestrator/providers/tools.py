"""File/shell tools for API-driven agent loops (openai-compat). Every tool is confined to the task worktree.

Confinement rules:
  * paths are resolved (symlinks included) and must stay inside `cwd`; absolute paths outside it are refused;
  * bash is offered only when "Bash" is in the department's tools, and each command must match the same
    prefix allowlist the Claude CLI gets (`Bash(uv *)` semantics: the command equals the prefix or starts with
    the prefix followed by a space). Chained commands (`;`, `&&`, `||`, `|`, `&`) are accepted only when every
    segment is allowed; command substitution, subshells, newlines and redirections are refused outright;
  * commands run with a timeout in their own session (killed as a group) and, when `sandbox_rw` is set and
    bubblewrap exists, inside the same OS sandbox as the Claude CLI provider.
Tool output is truncated so a single call cannot flood the model context (token economy)."""
from __future__ import annotations

import fnmatch
import os
import re
import shlex
import shutil
import signal
import subprocess
from pathlib import Path

MAX_OUT = 16000          # chars of tool output returned to the model
MAX_FILES = 400
MAX_MATCHES = 200
SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", ".orch", "dist", "build", ".mypy_cache", ".pytest_cache"}

# Department tool name (Claude Code vocabulary) -> tool exposed to the model.
TOOL_MAP = {"Read": "read_file", "Write": "write_file", "Edit": "edit_file", "Glob": "list_files",
            "Grep": "grep", "Bash": "bash"}

SPECS = {
    "read_file": {"description": "Read a text file (relative to the repository root). Returns numbered lines.",
                  "parameters": {"type": "object", "properties": {
                      "path": {"type": "string"}, "offset": {"type": "integer", "description": "1-based first line"},
                      "limit": {"type": "integer", "description": "max lines (default 400)"}}, "required": ["path"]}},
    "write_file": {"description": "Create or overwrite a file with the given content.",
                   "parameters": {"type": "object", "properties": {
                       "path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}},
    "edit_file": {"description": "Replace one exact, unique occurrence of `old` with `new` in a file.",
                  "parameters": {"type": "object", "properties": {
                      "path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}},
                      "required": ["path", "old", "new"]}},
    "list_files": {"description": "List files matching a glob pattern, e.g. 'src/**/*.py'.",
                   "parameters": {"type": "object", "properties": {"glob": {"type": "string"}}, "required": ["glob"]}},
    "grep": {"description": "Search file contents with a regular expression; optional glob filter on paths.",
             "parameters": {"type": "object", "properties": {
                 "pattern": {"type": "string"}, "glob": {"type": "string"}}, "required": ["pattern"]}},
    "bash": {"description": "Run an allowlisted shell command in the repository root.",
             "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},
}

SEPARATORS = {";", "&&", "||", "|", "&", ";;", "|&"}


class ToolError(Exception):
    pass


def _cut(text: str, n: int = MAX_OUT) -> str:
    return text if len(text) <= n else text[: n // 2] + f"\n... [{len(text) - n} chars truncated] ...\n" + text[-n // 2:]


def bash_allowed(command: str, allow: list[str]) -> tuple[bool, str]:
    """Check `command` against prefix rules. Returns (ok, reason)."""
    cmd = command.strip()
    if not cmd:
        return False, "empty command"
    if "\n" in cmd or "\r" in cmd:
        return False, "multi-line commands are not allowed"
    if "`" in cmd or "$(" in cmd or "<(" in cmd or ">(" in cmd:
        return False, "command substitution is not allowed"
    # Harmless fd plumbing is fine; everything else that redirects is refused (use write_file instead).
    cleaned = re.sub(r"(\d?>&\d|\d?>\s*/dev/null|&>\s*/dev/null)", " ", cmd)
    try:
        lex = shlex.shlex(cleaned, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError as e:
        return False, f"cannot parse command: {e}"
    segments: list[list[str]] = [[]]
    for tok in tokens:
        if tok in SEPARATORS:
            segments.append([])
        elif tok and set(tok) <= set("();<>|&"):
            if "<" in tok or ">" in tok:
                return False, "redirection is not allowed (use write_file)"
            return False, f"shell operator {tok!r} is not allowed"
        else:
            segments[-1].append(tok)
    prefixes = [p.split() for p in allow if p.strip()]
    for seg in segments:
        if not seg:
            return False, "empty command segment"
        if not any(seg[: len(p)] == p for p in prefixes):
            return False, f"command {' '.join(seg)[:80]!r} is not in the allowlist"
    return True, ""


class Workspace:
    """Executes tool calls for one agent run, confined to `cwd`."""

    def __init__(self, cwd: Path, tools: list[str], bash_allow: list[str] | None = None,
                 sandbox_rw: list[str] | None = None, bash_timeout: int = 600, on_start=None):
        self.cwd = Path(cwd).resolve()
        self.enabled = [TOOL_MAP[t] for t in tools if t in TOOL_MAP]
        if "edit_file" in self.enabled or "write_file" in self.enabled:   # Write and Edit imply each other
            self.enabled += [t for t in ("write_file", "edit_file") if t not in self.enabled]
        for t in ("read_file", "list_files", "grep"):                    # read-only tools are always safe
            if t not in self.enabled:
                self.enabled.append(t)
        self.bash_allow = list(bash_allow or [])
        self.sandbox_rw = sandbox_rw
        self.bash_timeout = bash_timeout
        self.on_start = on_start
        self.stopped = False          # a human stopped the run (SIGTERM to the command's process group)

    # --------------------------------------------------------------- schema
    def specs(self) -> list[dict]:
        return [{"type": "function", "function": {"name": n, **SPECS[n]}} for n in SPECS if n in self.enabled]

    # ---------------------------------------------------------------- paths
    def resolve(self, path: str) -> Path:
        if not isinstance(path, str) or not path.strip():
            raise ToolError("path is required")
        p = Path(os.path.expanduser(path))
        full = (p if p.is_absolute() else self.cwd / p).resolve()
        if full != self.cwd and self.cwd not in full.parents:
            raise ToolError(f"path {path!r} is outside the repository; access refused")
        if ".git" in full.relative_to(self.cwd).parts[:1]:
            raise ToolError("access to .git is refused")
        return full

    def rel(self, p: Path) -> str:
        return str(p.relative_to(self.cwd))

    # ---------------------------------------------------------------- tools
    def run(self, name: str, args: dict, timeout: float | None = None) -> tuple[str, bool]:
        """Returns (output, is_error)."""
        if name not in self.enabled:
            return f"tool {name!r} is not available", True
        try:
            fn = getattr(self, "t_" + name)
            return _cut(fn(**(args or {})) if name != "bash" else self.t_bash(timeout=timeout, **(args or {}))), False
        except ToolError as e:
            return str(e), True
        except TypeError as e:
            return f"bad arguments for {name}: {e}", True
        except OSError as e:
            return f"{name} failed: {e}", True

    def t_read_file(self, path: str, offset: int | None = None, limit: int | None = None) -> str:
        p = self.resolve(path)
        if not p.is_file():
            raise ToolError(f"{path}: no such file")
        lines = p.read_text(errors="replace").splitlines()
        start = max(1, int(offset or 1))
        n = max(1, int(limit or 400))
        chunk = lines[start - 1: start - 1 + n]
        body = "\n".join(f"{i:>5}\t{line}" for i, line in enumerate(chunk, start))
        more = len(lines) - (start - 1 + len(chunk))
        return body + (f"\n... {more} more lines (use offset)" if more > 0 else "")

    def t_write_file(self, path: str, content: str) -> str:
        p = self.resolve(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        return f"wrote {self.rel(p)} ({len(content)} chars)"

    def t_edit_file(self, path: str, old: str, new: str) -> str:
        p = self.resolve(path)
        if not p.is_file():
            raise ToolError(f"{path}: no such file")
        text = p.read_text()
        n = text.count(old) if old else 0
        if n != 1:
            raise ToolError(f"`old` must occur exactly once in {path} (found {n})")
        p.write_text(text.replace(old, new, 1))
        return f"edited {self.rel(p)}"

    def _walk(self):
        for root, dirs, files in os.walk(self.cwd):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            for f in sorted(files):
                full = Path(root) / f
                yield full, str(full.relative_to(self.cwd))

    @staticmethod
    def _match(rel: str, pattern: str) -> bool:
        if fnmatch.fnmatch(rel, pattern) or Path(rel).match(pattern):
            return True
        if pattern.startswith("**/"):
            return fnmatch.fnmatch(rel, pattern[3:])
        return "/" not in pattern and fnmatch.fnmatch(Path(rel).name, pattern) and pattern.startswith("*")

    def t_list_files(self, glob: str = "**/*") -> str:
        if glob.startswith("/") or ".." in Path(glob).parts:
            raise ToolError("glob must be relative to the repository root")
        out = [rel for _, rel in self._walk() if self._match(rel, glob or "**/*")]
        more = len(out) - MAX_FILES
        return "\n".join(out[:MAX_FILES]) + (f"\n... {more} more" if more > 0 else "") if out else "(no files)"

    def t_grep(self, pattern: str, glob: str | None = None) -> str:
        try:
            rx = re.compile(pattern)
        except re.error as e:
            raise ToolError(f"bad regex: {e}")
        hits: list[str] = []
        for full, rel in self._walk():
            if glob and not self._match(rel, glob):
                continue
            try:
                if full.stat().st_size > 2_000_000:
                    continue
                with open(full, errors="strict") as fh:
                    for i, line in enumerate(fh, 1):
                        if rx.search(line):
                            hits.append(f"{rel}:{i}:{line.rstrip()[:300]}")
                            if len(hits) >= MAX_MATCHES:
                                return "\n".join(hits) + "\n... (match limit reached)"
            except (UnicodeDecodeError, OSError):
                continue
        return "\n".join(hits) or "(no matches)"

    def t_bash(self, command: str, timeout: float | None = None) -> str:
        ok, why = bash_allowed(command, self.bash_allow)
        if not ok:
            raise ToolError(f"command refused: {why}")
        argv = ["bash", "-c", command]
        if self.sandbox_rw is not None and shutil.which("bwrap"):
            from .claude_cli import bwrap_prefix
            argv = bwrap_prefix(self.cwd, self.sandbox_rw) + argv
        limit = max(1.0, min(float(self.bash_timeout), float(timeout or self.bash_timeout)))
        proc = subprocess.Popen(argv, cwd=self.cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, start_new_session=True,
                                env={**os.environ, "CI": "1"})
        if callable(self.on_start):
            self.on_start(proc.pid)          # lets a human stop the running command (and with it the run)
        try:
            out, _ = proc.communicate(timeout=limit)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            out, _ = proc.communicate()
            return _cut(out or "") + f"\n[killed: command exceeded {limit:.0f}s]"
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)   # reap stragglers (background servers etc.)
            except (ProcessLookupError, PermissionError):
                pass
        if proc.returncode == -signal.SIGTERM:
            self.stopped = True
        return f"{out or ''}\n[exit {proc.returncode}]"
