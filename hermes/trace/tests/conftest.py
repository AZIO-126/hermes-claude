"""Shared pytest fixtures for the trace subsystem."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# Ensure the worktree root is importable as ``hermes.*`` when pytest
# is run from any subdirectory.
_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


@pytest.fixture()
def trace_home(tmp_path, monkeypatch):
    """Point the trace subsystem at a pristine temp directory."""
    home = tmp_path / "trace_home"
    home.mkdir()
    monkeypatch.setenv("HERMES_TRACE_HOME", str(home))
    # Keep rotation threshold low for rotation tests.
    monkeypatch.setenv("HERMES_TRACE_ROTATE_BYTES", "2048")
    yield home


@pytest.fixture()
def store(trace_home):
    from hermes.trace.store import TraceStore
    s = TraceStore(trace_home)
    yield s
    s.close()


@pytest.fixture()
def engine(store):
    from hermes.trace.nudge import NudgeEngine
    return NudgeEngine(store)


@pytest.fixture()
def fake_claude(tmp_path, monkeypatch):
    """Shell script that mimics ``claude --print`` returning canned markdown."""
    script = tmp_path / "fake_claude.sh"
    script.write_text(
        "#!/bin/sh\n"
        "cat <<'EOF'\n"
        "## Synthesized draft body\n"
        "The model proposes a reusable workflow.\n"
        "EOF\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("HERMES_CLAUDE_CMD", str(script))
    return script
