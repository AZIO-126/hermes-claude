"""E5 — Memory bootloader byte-determinism.

The bootloader docstring explicitly states:

    For any given DB state, THIS BOOTLOADER MUST EMIT BYTE-IDENTICAL
    OUTPUT. No "generated at" timestamps, no wall-clock references, no
    ordering based on ``time.time()`` floats. Determinism is a
    correctness invariant, not a nicety.

This test enforces that invariant through the full CLI subprocess path
(``python -m hermes.memory.cli bootload``), exercising the hook contract
exactly as Claude Code would invoke it.

We include stress cases designed to surface latent non-determinism:
  - Many rows per kind all sharing the same ``ts`` (forces LIMIT cut
    in ``MemoryStore.recent()`` to resolve ties one way only).
  - Mixed kinds (episodic + skill_note + fact) competing for the budget.
  - A compacted-memory row.
  - A budget tight enough that drop-from-tail logic runs.

If this ever starts failing, the bootloader or storage layer picked up
a wall-clock / hash-randomisation dependency and must be fixed at the
module level -- NEVER worked around in this test.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

HERMES_ROOT = Path(__file__).resolve().parents[2]


def _append_mix(db_path: Path) -> None:
    """Populate the DB with a determinism-stressing mix of rows."""
    sys.path.insert(0, str(HERMES_ROOT))
    from hermes.memory.store import MemoryStore

    s = MemoryStore(db_path)

    # 10 rows per kind -- exceeds top_k_per_kind=5, forcing LIMIT cut
    for i in range(10):
        s.append("fact", f"fact number {i} about project state X", meta={"i": i})
        s.append("skill_note", f"skill lesson {i} about tool Y", meta={"i": i})
        s.append("episodic", f"episode {i}: user ran workflow Z", meta={"i": i})

    # A couple of high-priority rows
    s.append("user_profile", "Test User, graduate student", meta={})
    s.append("preference", "prefers concise replies", meta={})

    # Force all ts to be identical -- worst case for LIMIT ordering.
    # SQLite's behaviour when ts ties exceed the LIMIT cut is
    # implementation-defined; a correct bootloader must still be stable.
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE raw_memory SET ts = 1700000000.0")
    conn.commit()
    conn.close()


def _run_bootload(db_path: Path) -> bytes:
    env = {**os.environ, "HERMES_MEMORY_DB": str(db_path), "PYTHONPATH": str(HERMES_ROOT)}
    r = subprocess.run(
        [sys.executable, "-m", "hermes.memory.cli", "bootload"],
        capture_output=True,
        env=env,
        timeout=15,
    )
    assert r.returncode == 0, f"bootload failed rc={r.returncode}: {r.stderr!r}"
    return r.stdout


def test_e5_bootload_byte_identical_across_invocations(tmp_path):
    """Two back-to-back bootload calls on the same DB produce identical bytes."""
    db = tmp_path / "memory.db"
    _append_mix(db)

    out1 = _run_bootload(db)
    out2 = _run_bootload(db)
    out3 = _run_bootload(db)

    assert out1 == out2, (
        "E5 FAIL: bootload nondeterministic between call 1 and 2. "
        f"len1={len(out1)} len2={len(out2)}. "
        f"First 200 bytes diff hunt: {out1[:200]!r} vs {out2[:200]!r}"
    )
    assert out2 == out3, "E5 FAIL: bootload nondeterministic between call 2 and 3"

    # Sanity: it's valid JSON and matches the SessionStart hook shape.
    payload = json.loads(out1.decode())
    assert "hookSpecificOutput" in payload, "bootload output missing hookSpecificOutput"
    hso = payload["hookSpecificOutput"]
    assert hso.get("hookEventName") == "SessionStart"
    assert "additionalContext" in hso
    assert len(hso["additionalContext"]) > 0, "expected non-empty context block"


def test_e5_bootload_deterministic_with_tight_budget(tmp_path):
    """Determinism must also hold when the budget forces items to be dropped."""
    db = tmp_path / "memory.db"
    _append_mix(db)

    env = {**os.environ, "HERMES_MEMORY_DB": str(db), "PYTHONPATH": str(HERMES_ROOT)}
    # Budget small enough that drop-from-tail kicks in
    r1 = subprocess.run(
        [sys.executable, "-m", "hermes.memory.cli", "bootload", "--budget", "400"],
        capture_output=True, env=env, timeout=15,
    )
    r2 = subprocess.run(
        [sys.executable, "-m", "hermes.memory.cli", "bootload", "--budget", "400"],
        capture_output=True, env=env, timeout=15,
    )
    assert r1.returncode == 0 and r2.returncode == 0
    assert r1.stdout == r2.stdout, (
        "E5 FAIL: tight-budget bootload nondeterministic. "
        f"len1={len(r1.stdout)} len2={len(r2.stdout)}"
    )


def test_e5_bootload_deterministic_with_compacted_row(tmp_path):
    """Include a compacted-memory row; output must still be stable."""
    db = tmp_path / "memory.db"
    _append_mix(db)

    # Insert a fake compacted row directly.
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO compacted_memory (summary, source_ids, source_count, ts, model) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            "summary of archived sessions on topic X",
            json.dumps([1, 2, 3]),
            3,
            1699999999.0,
            "test",
        ),
    )
    conn.commit()
    conn.close()

    out1 = _run_bootload(db)
    out2 = _run_bootload(db)
    assert out1 == out2, "E5 FAIL: compacted-row path nondeterministic"
    # And the compacted section must actually show up
    payload = json.loads(out1.decode())
    ctx = payload["hookSpecificOutput"]["additionalContext"]
    assert "COMPACTED" in ctx, f"expected compacted section in context; got: {ctx[:300]!r}"
