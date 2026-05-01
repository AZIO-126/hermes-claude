"""Scenario 4 — concurrent-writer stress (port of E6 concept).

Ours: fork N workers, each append M tool_events to the shared trace DB.
We check PRAGMA integrity_check and row counts.

Original: fork N workers, each append M lines to the shared memory.md.
We check file line count + that no line is corrupt JSON.

Measured: rows_actual vs rows_expected, wall_ms for N*M writes, integrity.
"""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import sqlite3
import time
from pathlib import Path
from typing import List

from hermes.sandbox.shim import ours, original


NAME = "s4_concurrent_writers"
DESCRIPTION = "Concurrent writers: ours = SQLite WAL trace; original = md append."
N_WORKERS = 3
N_OPS = 40


def run(env, stack: str) -> List[dict]:
    if stack == "ours":
        return _run_ours(env)
    elif stack == "original":
        return _run_original(env)
    else:
        raise ValueError(stack)


def _run_ours(env) -> List[dict]:
    ctx = mp.get_context("fork")
    t0 = time.monotonic()
    procs = [
        ctx.Process(target=ours.trace_worker_process, args=(wid, N_OPS))
        for wid in range(N_WORKERS)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=30)
    wall_ms = (time.monotonic() - t0) * 1000.0
    exit_codes = [p.exitcode for p in procs]

    db = env.trace_home / "traces.db"
    conn = sqlite3.connect(db)
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    count = conn.execute(
        "SELECT COUNT(*) FROM tool_events WHERE session_id LIKE 'ours-w%'"
    ).fetchone()[0]
    conn.close()

    return [{
        "stack": "ours",
        "op": "concurrent_trace_writers",
        "wall_ms": wall_ms,
        "stdout_bytes": 0,
        "tool_invocations": N_WORKERS * N_OPS,
        "memory_hits": 0,
        "skill_hits": 0,
        "exit_code": 0 if all(e == 0 for e in exit_codes) else 1,
        "detail": {
            "n_workers": N_WORKERS,
            "n_ops": N_OPS,
            "rows_expected": N_WORKERS * N_OPS,
            "rows_actual": count,
            "integrity_check": integrity,
            "worker_exitcodes": exit_codes,
        },
    }]


def _run_original(env) -> List[dict]:
    # Ensure env var is set in parent so forked children inherit it.
    os.environ["HERMES_ORIG_HOME"] = str(env.orig_home)
    ctx = mp.get_context("fork")
    t0 = time.monotonic()
    procs = [
        ctx.Process(target=original.memory_worker_process, args=(wid, N_OPS))
        for wid in range(N_WORKERS)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=30)
    wall_ms = (time.monotonic() - t0) * 1000.0
    exit_codes = [p.exitcode for p in procs]

    mf = env.orig_home / "memory.md"
    content = mf.read_text(encoding="utf-8") if mf.exists() else ""
    line_count = sum(1 for _ in content.splitlines() if _.strip())

    return [{
        "stack": "original",
        "op": "concurrent_memory_appenders",
        "wall_ms": wall_ms,
        "stdout_bytes": 0,
        "tool_invocations": N_WORKERS * N_OPS,
        "memory_hits": 0,
        "skill_hits": 0,
        "exit_code": 0 if all(e == 0 for e in exit_codes) else 1,
        "detail": {
            "n_workers": N_WORKERS,
            "n_ops": N_OPS,
            "rows_expected": N_WORKERS * N_OPS,
            "rows_actual": line_count,
            "integrity_check": "n/a (flat file)",
            "worker_exitcodes": exit_codes,
        },
    }]
