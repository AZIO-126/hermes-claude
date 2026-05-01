"""E7 — 24h-equivalent dry run.

Simulates a compressed "day in the life" of the Hermes stack and
writes a metrics report (``INTEGRATION_REPORT.md``). The run is
deliberately NOT a correctness test; it's a resource-envelope test:
wall-clock stays small, peak RSS stays bounded, SQLite DBs don't
balloon.

Workload mix (sized to finish in seconds, not hours):

  - 8 parallel sessions × 20 PostToolUse events each   → 160 hook invocations
  - 5 PreCompact events                                → 5 hook invocations
  - 3 evolution daemon passes (edge-case mock)         → 3 subprocess runs
  - Burst of 50 memory_search calls at the end         → realistic read load

All state lives in tmp_path. HERMES_CLAUDE_CMD is a cycling mock.

Assertions are intentionally LOOSE -- this test exists to catch
order-of-magnitude regressions (an accidental O(n²) write or a
runaway subprocess spawn), not to micro-benchmark.

The report is written unconditionally so a reviewer can eyeball
trends across branches: ``integration_tests/INTEGRATION_REPORT.md``.
"""
from __future__ import annotations

import json
import os
import resource
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import List

import pytest

HERMES_ROOT = Path(__file__).resolve().parents[2]
# By default the report is written inside tmp_path and thrown away — the
# checked-in INTEGRATION_REPORT.md stays stable across ordinary runs. To
# refresh the committed doc, opt in explicitly:
#     HERMES_E7_REPORT_PATH=integration_tests/INTEGRATION_REPORT.md pytest ...
# Any other path (e.g. a scratch dir) is honored as-is.
COMMITTED_REPORT_PATH = Path(__file__).parent / "INTEGRATION_REPORT.md"


def _resolve_report_path(tmp_path: Path) -> Path:
    override = os.environ.get("HERMES_E7_REPORT_PATH")
    if override:
        return Path(override)
    return tmp_path / "INTEGRATION_REPORT.md"


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------
def _peak_rss_mb() -> float:
    """Peak resident set size for this process tree, in MB.

    ``resource.ru_maxrss`` is in KB on Linux, bytes on macOS. We
    normalise by assuming <1 GB peak and picking the sensible unit.
    """
    rusage = resource.getrusage(resource.RUSAGE_SELF)
    child = resource.getrusage(resource.RUSAGE_CHILDREN)
    raw = rusage.ru_maxrss + child.ru_maxrss
    # macOS reports bytes, Linux reports KB; heuristic: if raw > 10^8 it's bytes.
    if raw > 10_000_000:
        return raw / (1024 * 1024)
    return raw / 1024


def _cycling_mock_claude(tmp_path: Path, responses: List[str], name: str = "e7_claude.sh") -> Path:
    counter = tmp_path / f"{name}.counter"
    counter.write_text("0")
    resp_file = tmp_path / f"{name}.responses"
    resp_file.write_text("\x1e".join(responses))
    script = tmp_path / name
    script.write_text(
        "#!/bin/bash\n"
        f"""python3 -c "
import sys
data = open(r'{resp_file}').read()
parts = data.split('\\x1e')
idx = int(open(r'{counter}').read().strip())
sys.stdout.write(parts[idx % len(parts)])
open(r'{counter}', 'w').write(str(idx + 1))
"
"""
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


def _run_hook(script_name: str, payload: dict, env: dict, timeout: float = 10.0) -> int:
    script = HERMES_ROOT / "hermes" / "trace" / "hooks" / script_name
    r = subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )
    return r.returncode


def _make_trace_db_for_evolution(path: Path, skill_name: str) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS traces (id INTEGER PRIMARY KEY, ts TEXT, session_id TEXT, "
        "skill_name TEXT, task_input TEXT, tool_name TEXT, tool_input TEXT, "
        "tool_output TEXT, success INTEGER, tags TEXT)"
    )
    for i in range(4):
        tag = "edge_case" if i == 3 else ""
        conn.execute(
            "INSERT INTO traces (skill_name, task_input, success, tags) VALUES (?, ?, ?, ?)",
            (skill_name, f"please do task number {i} with care", 1, tag),
        )
    conn.commit()
    conn.close()


def _build_evolution_responses(improved_skill: str) -> List[str]:
    resps: List[str] = []
    resps.append(improved_skill)
    for _ in range(4):
        resps.extend([
            "orig response",
            "mutant response better",
            '{"winner": "B", "reason": "better"}',
            '{"winner": "A", "reason": "better"}',
        ])
    for _ in range(40):
        resps.append("")
    return resps


# ---------------------------------------------------------------------------
# Main dry-run test
# ---------------------------------------------------------------------------
def test_e7_24h_equivalent_dry_run(isolated_env, tmp_path):
    """Mixed workload + metrics + INTEGRATION_REPORT.md."""
    start_wall = time.time()
    phase_timings: dict = {}

    trace_home = Path(os.environ["HERMES_TRACE_HOME"])
    mem_db = Path(os.environ["HERMES_MEMORY_DB"])
    env = {
        **os.environ,
        "PYTHONPATH": str(HERMES_ROOT),
    }

    # =====================================================================
    # Phase 1: 8 sessions × 20 tool events
    # =====================================================================
    phase_start = time.time()
    tool_names = ["Read", "Grep", "Edit", "Bash", "Write"]
    N_SESSIONS = 8
    N_EVENTS = 20
    for sid in range(N_SESSIONS):
        session_id = f"e7-sess-{sid:03d}"
        for i in range(N_EVENTS):
            tool = tool_names[i % len(tool_names)]
            payload = {
                "session_id": session_id,
                "tool_name": tool,
                "tool_input": {"idx": i, "content": f"work item {i}"},
                "tool_response": {"ok": True, "value": f"result {i}"},
                "cwd": "/tmp/e7",
            }
            rc = _run_hook("post_tool_use.py", payload, env)
            assert rc == 0, f"post_tool_use failed for {session_id}/{i}"
        # Stop each session
        rc = _run_hook("stop.py", {"session_id": session_id, "reason": "end_turn"}, env)
        assert rc == 0, f"stop failed for {session_id}"
    phase_timings["phase1_tool_events"] = time.time() - phase_start

    # =====================================================================
    # Phase 2: 5 PreCompact events across various sessions
    # =====================================================================
    phase_start = time.time()
    for sid in range(5):
        rc = _run_hook(
            "pre_compact.py",
            {"session_id": f"e7-sess-{sid:03d}", "transcript_path": str(tmp_path / "fake_tx.jsonl")},
            env,
        )
        assert rc == 0, f"pre_compact failed for session {sid}"
    phase_timings["phase2_pre_compact"] = time.time() - phase_start

    # =====================================================================
    # Phase 3: 3 evolution daemon passes
    # =====================================================================
    phase_start = time.time()
    evol_skills = tmp_path / "e7_skills"
    evol_skills.mkdir()
    evol_cmds = tmp_path / "e7_commands"
    evol_cmds.mkdir()
    evol_proposals = tmp_path / "e7_proposals"

    stub = """---
name: e7-skill
description: e7 test skill
---

# E7 Skill

## Steps
1. Read input.
2. Do work.
3. Report.
"""
    improved = stub.replace("2. Do work.", "2. Do work.\n3. Verify result.")
    (evol_skills / "e7-skill.md").write_text(stub)

    evol_trace_db = tmp_path / "e7_evol_traces.db"
    _make_trace_db_for_evolution(evol_trace_db, "e7-skill")

    mock_claude = _cycling_mock_claude(
        tmp_path, _build_evolution_responses(improved), "e7_evol.sh"
    )

    evol_env = {**env, "HERMES_CLAUDE_CMD": str(mock_claude)}

    for run_idx in range(3):
        r = subprocess.run(
            [
                sys.executable, "-m", "hermes.evolution.cli", "run",
                "--skills-root", str(evol_skills),
                "--commands-root", str(evol_cmds),
                "--trace-db", str(evol_trace_db),
                "--proposals-root", str(evol_proposals),
                "--budget", "tokens=10000000,time=300,calls=200",
                "--max-skills", "1",
                "--seed", str(run_idx),
                "--timeout", "5",
            ],
            capture_output=True, text=True, env=evol_env, timeout=60,
        )
        assert r.returncode == 0, f"evol run {run_idx} failed: {r.stderr}"
    phase_timings["phase3_evolution"] = time.time() - phase_start

    # =====================================================================
    # Phase 4: memory write + search burst
    # =====================================================================
    phase_start = time.time()
    sys.path.insert(0, str(HERMES_ROOT))
    from hermes.memory.store import MemoryStore
    mstore = MemoryStore(mem_db)
    # Seed a bunch of content first
    for i in range(100):
        mstore.append(
            "episodic",
            f"e7 session {i % 8} did task {i} on file /tmp/file{i}.py",
            meta={"idx": i},
        )
    # 50 search calls -- all queries MUST match the seeded content below
    # so hit counts are non-zero (otherwise we're not actually stressing
    # FTS5 reads).
    queries = ["task", "session", "file", "did", "e7"]
    for i in range(50):
        hits = mstore.search(queries[i % len(queries)], k=5)
        assert len(hits) >= 1, f"query {queries[i % len(queries)]!r} returned 0 hits"
    phase_timings["phase4_memory"] = time.time() - phase_start

    # =====================================================================
    # Metrics
    # =====================================================================
    wall_seconds = time.time() - start_wall
    peak_rss = _peak_rss_mb()

    # JSONL line count
    jsonl_lines = 0
    for f in trace_home.glob("**/*.jsonl"):
        with f.open() as fp:
            jsonl_lines += sum(1 for _ in fp)

    # Trace DB stats
    trace_dbs = list(trace_home.glob("**/*.db"))
    trace_db_size = sum(p.stat().st_size for p in trace_dbs)
    tool_event_rows = 0
    for db in trace_dbs:
        conn = sqlite3.connect(db)
        try:
            tool_event_rows += conn.execute("SELECT COUNT(*) FROM tool_events").fetchone()[0]
        except sqlite3.OperationalError:
            pass
        conn.close()

    # Memory DB stats
    mem_db_size = mem_db.stat().st_size if mem_db.exists() else 0
    conn = sqlite3.connect(mem_db)
    mem_rows = conn.execute("SELECT COUNT(*) FROM raw_memory").fetchone()[0]
    conn.close()

    # Evolution proposals
    proposal_dirs = list(evol_proposals.iterdir()) if evol_proposals.exists() else []
    n_proposals = len([p for p in proposal_dirs if p.is_dir()])

    metrics = {
        "wall_seconds": round(wall_seconds, 2),
        "peak_rss_mb": round(peak_rss, 1),
        "phase_timings": {k: round(v, 2) for k, v in phase_timings.items()},
        "tool_event_rows": tool_event_rows,
        "jsonl_lines": jsonl_lines,
        "trace_db_size_bytes": trace_db_size,
        "mem_rows": mem_rows,
        "mem_db_size_bytes": mem_db_size,
        "evolution_proposals_written": n_proposals,
        "workload": {
            "sessions": N_SESSIONS,
            "events_per_session": N_EVENTS,
            "pre_compacts": 5,
            "evolution_runs": 3,
            "memory_appends": 100,
            "memory_searches": 50,
        },
    }

    # --- loose resource-envelope assertions ---
    # If any of these fail, something regressed by at least an order of magnitude.
    assert wall_seconds < 120, f"E7 took {wall_seconds:.1f}s; expected <120s"
    assert peak_rss < 500, f"peak RSS {peak_rss:.1f}MB; expected <500MB"
    assert tool_event_rows == N_SESSIONS * N_EVENTS, (
        f"expected {N_SESSIONS * N_EVENTS} tool_events rows; got {tool_event_rows}"
    )
    assert jsonl_lines >= N_SESSIONS * N_EVENTS, (
        f"jsonl lines {jsonl_lines} < expected {N_SESSIONS * N_EVENTS}"
    )
    # Memory rows: 100 episodic. Some rows may dedup if content collides by
    # hash -- we crafted unique strings so count should be exactly 100.
    assert mem_rows == 100, f"expected 100 memory rows; got {mem_rows}"

    # --- write the report ---
    report = _render_report(metrics)
    report_path = _resolve_report_path(tmp_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report)


def _render_report(m: dict) -> str:
    w = m["workload"]
    return f"""# Hermes 24h-Equivalent Dry Run Report

> Generated by ``test_e7_24h_dry_run.py``. Do not hand-edit — next run overwrites.

## Workload

- {w['sessions']} sessions × {w['events_per_session']} PostToolUse events = {w['sessions'] * w['events_per_session']} hook invocations
- {w['pre_compacts']} PreCompact hooks
- {w['evolution_runs']} evolution daemon passes (CLI subprocess)
- {w['memory_appends']} memory appends, {w['memory_searches']} FTS5 searches

## Wall-clock & memory

| Metric | Value |
|---|---|
| Total wall-clock       | {m['wall_seconds']} s |
| Peak RSS (self + children) | {m['peak_rss_mb']} MB |

### Phase breakdown

| Phase | Seconds |
|---|---|
| 1. Tool-event hooks         | {m['phase_timings'].get('phase1_tool_events', 0)} |
| 2. PreCompact hooks         | {m['phase_timings'].get('phase2_pre_compact', 0)} |
| 3. Evolution daemon (×3)    | {m['phase_timings'].get('phase3_evolution', 0)} |
| 4. Memory append/search     | {m['phase_timings'].get('phase4_memory', 0)} |

## Storage

| Component | Rows | Size (bytes) |
|---|---|---|
| Trace DB tool_events | {m['tool_event_rows']} | {m['trace_db_size_bytes']:,} |
| Trace JSONL (lines)  | {m['jsonl_lines']} | — |
| Memory raw_memory    | {m['mem_rows']} | {m['mem_db_size_bytes']:,} |

## Evolution

- Proposals written: {m['evolution_proposals_written']}

## Resource-envelope caps (soft)

- wall-clock < 120 s
- peak RSS < 500 MB

If any of the above blew up, investigate before merging.
"""
