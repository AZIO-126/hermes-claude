"""Shared fixtures for hermes integration tests.

These tests exercise the MERGED Memory + Trace + Evolution subsystems
together. They run against the real modules (not mocks of our own code)
but isolate runtime state into tmp_path and install a mock
``HERMES_CLAUDE_CMD`` so no paid API is ever touched.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Iterator

import pytest


HERMES_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def hermes_root() -> Path:
    return HERMES_ROOT


@pytest.fixture
def mock_claude_script(tmp_path: Path) -> Path:
    """A deterministic stand-in for ``claude --print``.

    Reads stdin (prompt) and emits a tiny JSON envelope matching the
    real ``--output-format json`` shape. Deterministic: same input ⇒
    same output, so integration assertions are stable.
    """
    script = tmp_path / "mock_claude.sh"
    script.write_text(
        "#!/bin/bash\n"
        "read -t 1 -r LINE || true\n"
        'cat <<EOF\n'
        '{"type":"result","subtype":"success","is_error":false,'
        '"duration_ms":10,"num_turns":1,'
        '"result":"{\\"title\\":\\"mock-summary\\",\\"body\\":\\"mocked claude response\\",\\"score\\":0.8}",'
        '"stop_reason":"end_turn","session_id":"mock-session",'
        '"total_cost_usd":0.0}\n'
        'EOF\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return script


@pytest.fixture
def isolated_env(tmp_path: Path, mock_claude_script: Path, monkeypatch) -> Iterator[Path]:
    """Point every Hermes subsystem at a tmp dir + mock claude."""
    trace_home = tmp_path / "trace"
    mem_db = tmp_path / "memory.db"
    evol_state = tmp_path / "evol-state"
    trace_home.mkdir()
    evol_state.mkdir()

    monkeypatch.setenv("HERMES_TRACE_HOME", str(trace_home))
    monkeypatch.setenv("HERMES_MEMORY_DB", str(mem_db))
    monkeypatch.setenv("HERMES_EVOL_STATE_DIR", str(evol_state))
    monkeypatch.setenv("HERMES_CLAUDE_CMD", str(mock_claude_script))
    monkeypatch.setenv("HERMES_ROOT", str(HERMES_ROOT))

    yield tmp_path
