"""E6 — Concurrent writers across trace + memory stores.

Fork multiple processes each writing to the SAME trace DB and memory DB
simultaneously. Assert:
  - No SQLite corruption (PRAGMA integrity_check)
  - No lost writes (row counts match)
  - fcntl lock semantics hold on macOS
"""
from __future__ import annotations

import multiprocessing as mp
import os
import sqlite3
import sys
from pathlib import Path

import pytest

HERMES_ROOT = Path(__file__).resolve().parents[2]


def _trace_worker(worker_id, n, trace_home, mem_db, hermes_root):
    # Child process — set env + run appends.
    os.environ["HERMES_TRACE_HOME"] = str(trace_home)
    os.environ["HERMES_MEMORY_DB"] = str(mem_db)
    os.environ["HERMES_ROOT"] = str(hermes_root)
    if str(hermes_root) not in sys.path:
        sys.path.insert(0, str(hermes_root))

    from hermes.trace.store import TraceStore, TraceEvent, utc_iso_now
    from hermes.memory.store import MemoryStore

    tstore = TraceStore()
    mstore = MemoryStore(mem_db)

    sess = f"w{worker_id}"
    tstore.upsert_session(sess, agent_id=None, agent_type=None, cwd="/tmp/e6", ts=utc_iso_now(), is_error=False)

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
            input_digest=f"dig-{sess}-{i}",
            input_preview=f"input {i}",
            response_digest=f"resp-{sess}-{i}",
            response_preview=f"resp {i}",
            is_error=False,
            duration_ms=1,
            cwd="/tmp/e6",
            iters_since_skill_after=i + 1,
        )
        tstore.insert_tool_event(ev)
        mstore.append(
            "episodic",
            f"worker {sess} step {i} content",
            meta={"worker": sess, "step": i},
        )


def test_e6_concurrent_writers(isolated_env, tmp_path):
    trace_home = Path(os.environ["HERMES_TRACE_HOME"])
    mem_db = Path(os.environ["HERMES_MEMORY_DB"])

    N_WORKERS = 4
    N_OPS = 100

    ctx = mp.get_context("fork")
    procs = [
        ctx.Process(
            target=_trace_worker,
            args=(wid, N_OPS, trace_home, mem_db, HERMES_ROOT),
        )
        for wid in range(N_WORKERS)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0, f"worker failed: exitcode={p.exitcode}"

    # --- Integrity checks ---
    sys.path.insert(0, str(HERMES_ROOT))
    from hermes.trace.store import TraceStore
    from hermes.memory.store import MemoryStore

    # trace DB
    tstore = TraceStore()
    # PRAGMA integrity_check via direct sqlite connect — find the DB
    trace_dbs = list(trace_home.glob("**/*.db"))
    assert trace_dbs, "trace DB not found"
    for db in trace_dbs:
        conn = sqlite3.connect(db)
        row = conn.execute("PRAGMA integrity_check").fetchone()
        conn.close()
        assert row[0] == "ok", f"integrity check failed on {db}: {row[0]}"

    # memory DB integrity
    conn = sqlite3.connect(mem_db)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    # count raw memory rows — expect 4 * 100 = 400 (dedup keys differ because of "worker X step Y")
    count = conn.execute("SELECT COUNT(*) FROM raw_memory").fetchone()[0]
    conn.close()
    assert count == N_WORKERS * N_OPS, f"expected {N_WORKERS*N_OPS} memory rows, got {count}"

    # tool_events count — expect 400
    for db in trace_dbs:
        conn = sqlite3.connect(db)
        row = conn.execute("SELECT COUNT(*) FROM tool_events").fetchone()
        conn.close()
        # Only the primary trace DB has tool_events
        if row and row[0] > 0:
            assert row[0] == N_WORKERS * N_OPS, f"tool_events count {row[0]} != {N_WORKERS*N_OPS}"
            break
    else:
        pytest.fail("no DB had tool_events rows")
