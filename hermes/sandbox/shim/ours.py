"""Adapter around the Hermes-native ("ours") stack.

Gives the runner a single entry point per scenario primitive:

* ``answer_question(prompt)`` — dispatches to memory search (FTS5) then
  calls the mock claude via evolution.claude_cli.run_claude.
* ``record_tool_event(...)`` — writes a real TraceEvent through
  ``hermes.trace.store.TraceStore``.
* ``bootload()`` — runs ``hermes.memory.bootloader.emit_hook_output``.
* ``pre_compact(transcript_path)`` — invokes the PreCompact hook.
* ``run_evolution_daemon(...)`` — kicks the evolution daemon once.

Each entry point returns a dict of structural facts (rows written,
bytes in/out, hits, etc.) that the runner serializes to JSONL.

The adapter mutates NO process-level env: it reads HERMES_* env vars
set by the runner. All file I/O lands under the sandbox env dir.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional


# Ensure repo root is importable without forcing sys.path on callers.
_HERE = Path(__file__).resolve()
_REPO_ROOT = _HERE.parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


@dataclass
class OursResult:
    stack: str = "ours"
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


def _env_paths() -> Dict[str, Path]:
    trace_home = Path(os.environ["HERMES_TRACE_HOME"])
    mem_db = Path(os.environ["HERMES_MEMORY_DB"])
    trace_home.mkdir(parents=True, exist_ok=True)
    mem_db.parent.mkdir(parents=True, exist_ok=True)
    return {"trace_home": trace_home, "mem_db": mem_db}


def _token_count(s: str) -> int:
    """Rough word-based token proxy (deterministic, no tokenizer dep)."""
    return len(s.split())


# ---------------------------------------------------------------------------
# Memory search + mock claude call
# ---------------------------------------------------------------------------
def answer_question(prompt: str, *, session_id: str = "scn-ours") -> OursResult:
    from hermes.memory.store import MemoryStore
    from hermes.evolution.claude_cli import run_claude

    paths = _env_paths()
    mstore = MemoryStore(paths["mem_db"])

    t0 = time.monotonic()
    hits = mstore.search(prompt, k=5)
    call = run_claude(prompt, timeout=10.0)
    wall_ms = (time.monotonic() - t0) * 1000.0
    mstore.close()

    return OursResult(
        op="answer_question",
        wall_ms=wall_ms,
        stdout_bytes=len(call.stdout.encode("utf-8")),
        tool_invocations=1,
        memory_hits=len(hits),
        skill_hits=0,
        exit_code=call.exit_code,
        detail={
            "claude_wall_s": call.wall_seconds,
            "response_tokens": _token_count(call.stdout),
            "hit_ids": [h.id for h in hits],
            "hit_previews": [h.content[:60] for h in hits[:3]],
            "timed_out": call.timed_out,
        },
    )


# ---------------------------------------------------------------------------
# Tool-event trace append + evolution-daemon end-to-end
# ---------------------------------------------------------------------------
def record_tool_sequence(
    session_id: str,
    tool_names: List[str],
    *,
    cwd: str = "/tmp/sandbox",
) -> OursResult:
    from hermes.trace.store import TraceStore, TraceEvent, utc_iso_now

    t0 = time.monotonic()
    tstore = TraceStore()
    tstore.upsert_session(
        session_id,
        agent_id=None,
        agent_type=None,
        cwd=cwd,
        ts=utc_iso_now(),
        is_error=False,
    )
    for i, tool in enumerate(tool_names):
        ev = TraceEvent(
            schema_version=1,
            ts=utc_iso_now(),
            session_id=session_id,
            agent_id=None,
            agent_type=None,
            event="post_tool_use",
            tool_name=tool,
            tool_use_id=f"{session_id}-{i}",
            input_digest=f"dig-{session_id}-{i}",
            input_preview=f"input for {tool}",
            response_digest=f"resp-{session_id}-{i}",
            response_preview=f"ok {tool}",
            is_error=False,
            duration_ms=1,
            cwd=cwd,
            iters_since_skill_after=i + 1,
        )
        tstore.insert_tool_event(ev)
    wall_ms = (time.monotonic() - t0) * 1000.0

    # count rows
    db = Path(os.environ["HERMES_TRACE_HOME"]) / "traces.db"
    conn = sqlite3.connect(db)
    rows = conn.execute(
        "SELECT COUNT(*) FROM tool_events WHERE session_id=?", (session_id,)
    ).fetchone()[0]
    conn.close()

    return OursResult(
        op="record_tool_sequence",
        wall_ms=wall_ms,
        stdout_bytes=0,
        tool_invocations=len(tool_names),
        memory_hits=0,
        skill_hits=0,
        exit_code=0,
        detail={"rows_written": rows, "tool_sequence": tool_names},
    )


def run_evolution_once(
    *,
    skills_roots: List[Path],
    commands_roots: List[Path],
    trace_db: Path,
    proposals_root: Path,
    max_skills: int = 2,
    timeout_per_call: float = 10.0,
) -> OursResult:
    from hermes.evolution.budget import Budget
    from hermes.evolution.daemon import run as evol_run

    t0 = time.monotonic()
    budget = Budget(max_tokens=200_000, max_seconds=120, max_calls=50)
    report = evol_run(
        skills_roots=skills_roots,
        commands_roots=commands_roots,
        trace_db=trace_db,
        proposals_root=proposals_root,
        budget=budget,
        max_skills=max_skills,
        random_seed=7,
        timeout_per_call=timeout_per_call,
    )
    wall_ms = (time.monotonic() - t0) * 1000.0

    proposals = list(proposals_root.glob("*/RATIONALE.md"))
    return OursResult(
        op="run_evolution_once",
        wall_ms=wall_ms,
        stdout_bytes=0,
        tool_invocations=report.total_calls if hasattr(report, "total_calls") else 0,
        memory_hits=0,
        skill_hits=len(report.skills_processed),
        exit_code=0,
        detail={
            "run_id": report.run_id,
            "status": report.status,
            "skills_processed": len(report.skills_processed),
            "proposals_emitted": len(proposals),
        },
    )


def bootload(session_id: str = "scn-ours") -> OursResult:
    from hermes.memory.store import MemoryStore
    from hermes.memory.bootloader import emit_hook_output

    paths = _env_paths()
    t0 = time.monotonic()
    mstore = MemoryStore(paths["mem_db"])
    payload = emit_hook_output(mstore)
    mstore.close()
    wall_ms = (time.monotonic() - t0) * 1000.0

    try:
        parsed = json.loads(payload)
        text = (
            parsed.get("hookSpecificOutput", {}).get("additionalContext", "")
        ) or ""
    except json.JSONDecodeError:
        parsed = {}
        text = payload

    return OursResult(
        op="bootload",
        wall_ms=wall_ms,
        stdout_bytes=len(payload.encode("utf-8")),
        tool_invocations=0,
        memory_hits=sum(1 for ln in text.splitlines() if ln.strip()),
        skill_hits=0,
        exit_code=0,
        detail={
            "payload_chars": len(text),
            "payload_preview": text[:160],
        },
    )


def pre_compact(transcript: str) -> OursResult:
    """Invoke the PreCompact hook via subprocess, feeding a transcript-shaped
    JSON blob on stdin, and return structural facts about what it emitted."""
    t0 = time.monotonic()
    hook = _REPO_ROOT / "hermes/trace/hooks/pre_compact.py"
    payload = {
        "session_id": "scn-precompact",
        "cwd": "/tmp/sandbox",
        "hook_event_name": "PreCompact",
        "transcript_path": transcript,
        "trigger": "manual",
        "custom_instructions": "",
    }
    env = {**os.environ, "PYTHONPATH": str(_REPO_ROOT)}
    proc = subprocess.run(
        [sys.executable, str(hook)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=10.0,
        env=env,
    )
    wall_ms = (time.monotonic() - t0) * 1000.0

    out = proc.stdout or ""
    return OursResult(
        op="pre_compact",
        wall_ms=wall_ms,
        stdout_bytes=len(out.encode("utf-8")),
        tool_invocations=0,
        memory_hits=0,
        skill_hits=0,
        exit_code=proc.returncode,
        detail={
            "stdout_preview": out[:200],
            "stderr_preview": (proc.stderr or "")[:200],
        },
    )


# ---------------------------------------------------------------------------
# Concurrent-write stress helper (re-used by scenario 4)
# ---------------------------------------------------------------------------
def trace_worker_process(worker_id: int, n: int) -> None:
    """Run as a forked child. Writes n trace rows to the shared trace DB."""
    from hermes.trace.store import TraceStore, TraceEvent, utc_iso_now

    tstore = TraceStore()
    sess = f"ours-w{worker_id}"
    tstore.upsert_session(
        sess, agent_id=None, agent_type=None, cwd="/tmp/sbx",
        ts=utc_iso_now(), is_error=False,
    )
    for i in range(n):
        ev = TraceEvent(
            schema_version=1,
            ts=utc_iso_now(),
            session_id=sess,
            agent_id=None,
            agent_type=None,
            event="post_tool_use",
            tool_name="Bash",
            tool_use_id=f"{sess}-{i}",
            input_digest=f"d-{sess}-{i}",
            input_preview=f"input {i}",
            response_digest=f"r-{sess}-{i}",
            response_preview=f"out {i}",
            is_error=False,
            duration_ms=1,
            cwd="/tmp/sbx",
            iters_since_skill_after=i + 1,
        )
        tstore.insert_tool_event(ev)
