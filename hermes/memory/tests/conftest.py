"""Shared pytest fixtures.

Default policy: the compactor's LLM call is ALWAYS mocked via
``HERMES_CLAUDE_CMD``. Tests that need a different mock override the fixture.
"""
from __future__ import annotations

import os
import stat
import sys
import textwrap
from pathlib import Path
from typing import Callable

import pytest

# Make the repo root importable so tests can `from hermes.memory import ...`
# without requiring an install step.
ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "mem.db"


def _write_mock(path: Path, script: str) -> Path:
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


@pytest.fixture
def fake_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], Path]:
    """Factory: install a shell-script mock for `claude --print` into PATH.

    The script must output a single-line JSON object matching
    ``claude --print --output-format json`` conventions: at minimum a
    ``result`` field containing the assistant's text output.
    """
    def _install(script: str) -> Path:
        mock_path = tmp_path / "fake_claude.sh"
        _write_mock(mock_path, textwrap.dedent(script))
        monkeypatch.setenv("HERMES_CLAUDE_CMD", str(mock_path))
        return mock_path

    return _install


@pytest.fixture(autouse=True)
def _default_mock(fake_claude: Callable[[str], Path]) -> None:
    """Unless a test overrides, default to a mock that returns a trivial summary.

    This prevents any test from accidentally invoking the real `claude`
    binary and spending tokens.
    """
    fake_claude(
        """#!/bin/sh
        cat <<'JSON'
        {"type":"result","subtype":"success","is_error":false,"result":"{\\"summary\\": \\"MOCK_SUMMARY_DEFAULT\\"}"}
        JSON
        """
    )
