"""Adapter for the ORIGINAL Hermes (pre-refactor) skill-based workflow.

This reimplementation mirrors what the repo looked like on ``main`` before
the Memory/Trace/Evolution subsystems were grafted in:

* Skills live as markdown files in ``commands/`` (glob'd at call time).
* Memory is a flat ``memory.md`` file appended to, searched by substring.
* "Tool use" is a best-effort log line written to ``tool_use.log``.
* There is no trace DB, no hooks, no SQLite FTS5, no evolution.
* Concurrency is advisory-lock best-effort on the flat files.

Same mock ``claude --print`` backend is used, so the comparison isolates
plumbing from LLM behaviour.

The adapter reads env vars ``HERMES_ORIG_HOME`` (base dir for flat files)
and ``HERMES_CLAUDE_CMD`` (mock binary path).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional


@dataclass
class OriginalResult:
    stack: str = "original"
    op: str = ""
    wall_ms: float = 0.0
    stdout_bytes: int = 0
    tool_invocations: int = 0
    memory_hits: int = 0
    skill_hits: int = 0
    exit_code: int = 0
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_jsonable(self) -> Dict[str, Any]:
        return asdict(self)


def _home() -> Path:
    h = Path(os.environ["HERMES_ORIG_HOME"])
    h.mkdir(parents=True, exist_ok=True)
    (h / "commands").mkdir(exist_ok=True)
    return h


def _memory_file() -> Path:
    return _home() / "memory.md"


def _tool_log() -> Path:
    return _home() / "tool_use.log"


def _token_count(s: str) -> int:
    return len(s.split())


# ---------------------------------------------------------------------------
# Flat-file memory append (file-lock optional)
# ---------------------------------------------------------------------------
def _append_memory_line(line: str) -> None:
    mf = _memory_file()
    with open(mf, "a", encoding="utf-8") as f:
        try:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            f.write(line.rstrip("\n") + "\n")
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except (ImportError, OSError):
            f.write(line.rstrip("\n") + "\n")


def _substring_search(query: str, *, limit: int = 5) -> List[str]:
    mf = _memory_file()
    if not mf.exists():
        return []
    tokens = [t.lower() for t in re.findall(r"\w+", query) if len(t) >= 3]
    hits = []
    with open(mf, "r", encoding="utf-8") as f:
        for line in f:
            low = line.lower()
            if any(t in low for t in tokens):
                hits.append(line.rstrip("\n"))
                if len(hits) >= limit:
                    break
    return hits


# ---------------------------------------------------------------------------
# Skill discovery (grep/glob)
# ---------------------------------------------------------------------------
def _discover_skills(query: str) -> List[Path]:
    cmd_dir = _home() / "commands"
    matches: List[Path] = []
    tokens = [t.lower() for t in re.findall(r"\w+", query) if len(t) >= 3]
    if not tokens:
        return matches
    for skill_path in sorted(cmd_dir.glob("*.md")):
        try:
            text = skill_path.read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            continue
        if any(t in text for t in tokens):
            matches.append(skill_path)
    return matches


# ---------------------------------------------------------------------------
# Claude subprocess call (same mock as ours)
# ---------------------------------------------------------------------------
def _call_claude(prompt: str, *, timeout: float = 10.0) -> subprocess.CompletedProcess:
    cmd = os.environ.get("HERMES_CLAUDE_CMD", "claude").split()
    return subprocess.run(
        cmd,
        input=prompt,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


# ---------------------------------------------------------------------------
# Public ops (parallel to ours.py shape)
# ---------------------------------------------------------------------------
def answer_question(prompt: str, *, session_id: str = "scn-orig") -> OriginalResult:
    t0 = time.monotonic()
    hits = _substring_search(prompt, limit=5)
    skills = _discover_skills(prompt)
    # Inject hits + skill hints into prompt (old-Hermes style: simple concat).
    augmented = prompt
    if hits:
        augmented = "Relevant memory:\n" + "\n".join(f"- {h}" for h in hits) + "\n\n" + prompt
    if skills:
        augmented += "\n\n(Skill hint: " + ", ".join(s.stem for s in skills) + ")"
    proc = _call_claude(augmented)
    wall_ms = (time.monotonic() - t0) * 1000.0

    return OriginalResult(
        op="answer_question",
        wall_ms=wall_ms,
        stdout_bytes=len((proc.stdout or "").encode("utf-8")),
        tool_invocations=1,
        memory_hits=len(hits),
        skill_hits=len(skills),
        exit_code=proc.returncode,
        detail={
            "response_tokens": _token_count(proc.stdout or ""),
            "hit_previews": [h[:60] for h in hits[:3]],
            "skill_paths": [str(s) for s in skills[:3]],
        },
    )


def record_tool_sequence(
    session_id: str,
    tool_names: List[str],
    *,
    cwd: str = "/tmp/sandbox",
) -> OriginalResult:
    """Original has no trace DB — just append a best-effort log line per tool."""
    t0 = time.monotonic()
    log = _tool_log()
    try:
        import fcntl  # type: ignore
    except ImportError:  # pragma: no cover
        fcntl = None  # type: ignore
    lines_before = _count_lines(log)
    with open(log, "a", encoding="utf-8") as f:
        if fcntl is not None:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        for i, tool in enumerate(tool_names):
            f.write(
                json.dumps({
                    "ts": time.time(),
                    "session_id": session_id,
                    "tool": tool,
                    "seq": i,
                    "cwd": cwd,
                }) + "\n"
            )
        if fcntl is not None:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    wall_ms = (time.monotonic() - t0) * 1000.0
    lines_after = _count_lines(log)

    return OriginalResult(
        op="record_tool_sequence",
        wall_ms=wall_ms,
        stdout_bytes=0,
        tool_invocations=len(tool_names),
        memory_hits=0,
        skill_hits=0,
        exit_code=0,
        detail={
            "rows_written": lines_after - lines_before,
            "tool_sequence": tool_names,
        },
    )


def run_evolution_once(**_kwargs) -> OriginalResult:
    """Original has no evolution daemon. Return a no-op that records skipped."""
    return OriginalResult(
        op="run_evolution_once",
        wall_ms=0.0,
        stdout_bytes=0,
        tool_invocations=0,
        memory_hits=0,
        skill_hits=0,
        exit_code=0,
        detail={
            "status": "not_supported",
            "note": "original Hermes has no evolution daemon",
            "proposals_emitted": 0,
        },
    )


def bootload(session_id: str = "scn-orig") -> OriginalResult:
    """Original bootload = byte-identical re-read of memory.md, slap in context."""
    t0 = time.monotonic()
    mf = _memory_file()
    if mf.exists():
        text = mf.read_text(encoding="utf-8", errors="replace")
    else:
        text = ""
    wall_ms = (time.monotonic() - t0) * 1000.0
    payload = f"<memory>\n{text}\n</memory>"
    return OriginalResult(
        op="bootload",
        wall_ms=wall_ms,
        stdout_bytes=len(payload.encode("utf-8")),
        tool_invocations=0,
        memory_hits=sum(1 for ln in text.splitlines() if ln.strip()),
        skill_hits=0,
        exit_code=0,
        detail={
            "payload_chars": len(payload),
            "payload_preview": payload[:160],
        },
    )


def pre_compact(transcript: str) -> OriginalResult:
    """Original compaction: truncate transcript to last N lines, no summary."""
    t0 = time.monotonic()
    p = Path(transcript)
    if p.exists():
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    else:
        lines = []
    tail = lines[-200:]
    out = "\n".join(tail)
    wall_ms = (time.monotonic() - t0) * 1000.0
    return OriginalResult(
        op="pre_compact",
        wall_ms=wall_ms,
        stdout_bytes=len(out.encode("utf-8")),
        tool_invocations=0,
        memory_hits=0,
        skill_hits=0,
        exit_code=0,
        detail={
            "tail_lines": len(tail),
            "preview": out[:200],
        },
    )


def _count_lines(p: Path) -> int:
    if not p.exists():
        return 0
    with open(p, "rb") as f:
        return sum(1 for _ in f)


# ---------------------------------------------------------------------------
# Seed helper — scenarios call this to pre-populate memory + skills
# ---------------------------------------------------------------------------
def seed_memory(lines: List[str]) -> None:
    for ln in lines:
        _append_memory_line(ln)


def seed_skills(skills: Dict[str, str]) -> None:
    cmd_dir = _home() / "commands"
    cmd_dir.mkdir(exist_ok=True)
    for name, body in skills.items():
        (cmd_dir / f"{name}.md").write_text(body, encoding="utf-8")


# ---------------------------------------------------------------------------
# Concurrent-write stress worker
# ---------------------------------------------------------------------------
def memory_worker_process(worker_id: int, n: int) -> None:
    """Forked child. Appends n lines to the shared memory.md with advisory lock."""
    for i in range(n):
        _append_memory_line(f"worker {worker_id} step {i} content")
