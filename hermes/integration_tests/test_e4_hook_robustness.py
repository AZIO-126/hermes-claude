"""E4 — Hook robustness.

Hooks must NEVER break Claude Code. Every failure mode exits 0.

Coverage:
  - corrupted JSON stdin → exit 0
  - empty stdin → exit 0
  - missing required keys → exit 0
  - deliberately-corrupted trace DB → exit 0 (hook logs error, moves on)
  - memory bootloader with missing DB → exit 0 with minimal payload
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
HOOKS = HERMES_ROOT / "hermes" / "trace" / "hooks"

TRACE_HOOK_SCRIPTS = [
    "post_tool_use.py",
    "stop.py",
    "pre_compact.py",
    "user_prompt_submit.py",
]


def _run(script_path: Path, stdin_text: str, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(script_path)],
        input=stdin_text,
        capture_output=True,
        text=True,
        env={**os.environ, **env},
        timeout=10,
    )


@pytest.fixture
def env(isolated_env):
    return {
        "HERMES_TRACE_HOME": os.environ["HERMES_TRACE_HOME"],
        "HERMES_MEMORY_DB": os.environ["HERMES_MEMORY_DB"],
        "HERMES_CLAUDE_CMD": os.environ["HERMES_CLAUDE_CMD"],
        "HERMES_ROOT": os.environ["HERMES_ROOT"],
        "PYTHONPATH": os.environ["HERMES_ROOT"],
    }


@pytest.mark.parametrize("script", TRACE_HOOK_SCRIPTS)
def test_e4_corrupted_json(script, env):
    r = _run(HOOKS / script, "this is not json at all {", env)
    assert r.returncode == 0, f"{script} exited {r.returncode} on corrupted JSON: stderr={r.stderr!r}"


@pytest.mark.parametrize("script", TRACE_HOOK_SCRIPTS)
def test_e4_empty_stdin(script, env):
    r = _run(HOOKS / script, "", env)
    assert r.returncode == 0, f"{script} exited {r.returncode} on empty stdin"


@pytest.mark.parametrize("script", TRACE_HOOK_SCRIPTS)
def test_e4_missing_keys(script, env):
    # Valid JSON but missing session_id / tool_name / etc.
    r = _run(HOOKS / script, json.dumps({"random": "payload"}), env)
    assert r.returncode == 0, f"{script} exited {r.returncode} on missing keys"


def test_e4_corrupted_trace_db(env):
    """Corrupt the SQLite header; hook must not raise."""
    # Ensure DB exists by running one happy-path event first.
    first = _run(
        HOOKS / "post_tool_use.py",
        json.dumps({"session_id": "s", "tool_name": "Read", "tool_input": {"x": 1}, "tool_response": {}}),
        env,
    )
    assert first.returncode == 0

    # Find the traces DB and truncate it to garbage.
    home = Path(os.environ["HERMES_TRACE_HOME"])
    dbs = list(home.glob("**/*.db"))
    assert dbs, f"expected a DB under {home}"
    for db in dbs:
        db.write_bytes(b"\x00" * 100 + b"not a sqlite file " * 10)

    # Now drive a second event with corrupted DB.
    r = _run(
        HOOKS / "post_tool_use.py",
        json.dumps({"session_id": "s", "tool_name": "Bash", "tool_input": {"command": "ls"}, "tool_response": {}}),
        env,
    )
    assert r.returncode == 0, f"corrupted DB crashed hook: stderr={r.stderr!r}"


def test_e4_bootloader_missing_db(tmp_path, monkeypatch):
    """Memory bootloader with no DB present yet must still exit 0 with valid JSON."""
    phantom_db = tmp_path / "does-not-exist.db"
    monkeypatch.setenv("HERMES_MEMORY_DB", str(phantom_db))
    monkeypatch.setenv("PYTHONPATH", str(HERMES_ROOT))

    r = subprocess.run(
        [sys.executable, "-m", "hermes.memory.cli", "bootload"],
        capture_output=True, text=True, timeout=10,
        env={**os.environ, "HERMES_MEMORY_DB": str(phantom_db), "PYTHONPATH": str(HERMES_ROOT)},
    )
    assert r.returncode == 0, f"bootloader failed: {r.stderr}"
    # Output must be valid JSON (SessionStart hook contract)
    payload = json.loads(r.stdout)
    assert "hookSpecificOutput" in payload or "additionalContext" in payload or payload == {}
