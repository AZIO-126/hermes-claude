"""E1 — Full pipeline smoke test.

Simulates a real Claude Code session:
  1. UserPromptSubmit → (no hook logic we need to assert here; just that it runs)
  2. 6 x PostToolUse events (Read, Grep, Edit, Bash, Bash, Write)
  3. Stop event

Asserts:
  - JSONL trace file grew with 6 events
  - SQLite tool_events table has 6 rows for the session
  - Memory store can be appended + searched cross-module (via the MCP
    server API — imported directly, so we assert the library surface
    not the JSON-RPC surface; JSON-RPC is asserted in E2).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERMES_ROOT = Path(__file__).resolve().parents[2]


def _hook_payload(session_id: str, tool_name: str, tool_input=None, tool_response=None):
    return {
        "session_id": session_id,
        "tool_name": tool_name,
        "tool_input": tool_input or {"x": 1},
        "tool_response": tool_response or {"ok": True},
        "cwd": "/tmp/e1",
    }


def _run_hook(script_name: str, payload: dict, env: dict) -> subprocess.CompletedProcess:
    script = HERMES_ROOT / "hermes" / "trace" / "hooks" / script_name
    return subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env={**os.environ, **env},
        timeout=10,
    )


def test_e1_full_pipeline(isolated_env, tmp_path):
    """Replay a session and assert trace+memory are wired end-to-end."""
    env = {
        "HERMES_TRACE_HOME": os.environ["HERMES_TRACE_HOME"],
        "HERMES_MEMORY_DB": os.environ["HERMES_MEMORY_DB"],
        "HERMES_CLAUDE_CMD": os.environ["HERMES_CLAUDE_CMD"],
        "HERMES_ROOT": os.environ["HERMES_ROOT"],
        "PYTHONPATH": os.environ["HERMES_ROOT"],
    }
    session_id = "e1-sess-001"

    # Fire 6 tool events
    tool_sequence = [
        ("Read", {"file_path": "/tmp/x.py"}),
        ("Grep", {"pattern": "import"}),
        ("Edit", {"file_path": "/tmp/x.py", "old_string": "a", "new_string": "b"}),
        ("Bash", {"command": "ls"}),
        ("Bash", {"command": "pwd"}),
        ("Write", {"file_path": "/tmp/y.py", "content": "pass"}),
    ]
    for name, tin in tool_sequence:
        r = _run_hook("post_tool_use.py", _hook_payload(session_id, name, tin), env)
        assert r.returncode == 0, f"post_tool_use exited {r.returncode}: {r.stderr}"

    # Stop hook
    stop_payload = {"session_id": session_id, "reason": "end_turn"}
    r = _run_hook("stop.py", stop_payload, env)
    assert r.returncode == 0, f"stop exited {r.returncode}: {r.stderr}"

    # --- Assert trace-side state ---
    sys.path.insert(0, str(HERMES_ROOT))
    from hermes.trace.store import TraceStore

    tstore = TraceStore()
    events = tstore.recent_tool_events(session_id, limit=100)
    assert len(events) == 6, f"expected 6 tool_events rows, got {len(events)}: {events}"
    tool_names = {e[0] for e in events}
    assert tool_names == {"Read", "Grep", "Edit", "Bash", "Write"}

    # JSONL file exists and has exactly 6 lines (one per event)
    jsonl_files = list(Path(os.environ["HERMES_TRACE_HOME"]).glob("**/*.jsonl"))
    assert jsonl_files, "no JSONL trace file created"
    total_lines = sum(
        sum(1 for _ in f.open()) for f in jsonl_files
    )
    assert total_lines == 6, f"expected 6 JSONL lines total, got {total_lines}"

    # --- Assert memory-side state (library API, not JSON-RPC) ---
    from hermes.memory.store import MemoryStore

    mstore = MemoryStore(os.environ["HERMES_MEMORY_DB"])
    # append a memory derived from the trace (simulating a decision to persist)
    result = mstore.append(
        "episodic",
        f"session {session_id} edited /tmp/x.py and /tmp/y.py",
        meta={"session": session_id},
    )
    assert result.get("id") and not result.get("deduped")

    # search for it
    hits = mstore.search("/tmp/x.py", k=5)
    assert len(hits) >= 1
    assert any("/tmp/x.py" in h.content for h in hits)
