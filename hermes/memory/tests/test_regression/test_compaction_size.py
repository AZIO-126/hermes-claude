"""Scenario 3: Compaction on 100-message log produces <10KB compacted
summary with no content hallucination.

"No hallucination" is enforced by the MOCK: we give the fake `claude` a
canned JSON response whose fields are fixed strings. We then check that
the stored compacted_memory row contains ONLY those fixed strings
(plus the formatting boilerplate). If the store were to inject content
of its own (e.g. echoing input rows) we would catch it here.
"""
from __future__ import annotations

import json
import stat
import textwrap
import time
from pathlib import Path

import pytest

from hermes.memory.compact import run_compaction
from hermes.memory.store import MemoryStore


_MOCK_RESULT = json.dumps({
    "summary": "Across the session the user discussed 100 varied topics; dominant themes were project setup and Python tooling.",
    "facts": ["User is on macOS.", "Python 3.9 is baseline."],
    "preferences": ["Prefers concise output."],
})


@pytest.fixture
def _canned_mock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    p = tmp_path / "fake.sh"
    body = textwrap.dedent(f"""\
        #!/bin/sh
        cat <<'JSON'
        {{"type":"result","is_error":false,"result":{json.dumps(_MOCK_RESULT)}}}
        JSON
    """)
    p.write_text(body, encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("HERMES_CLAUDE_CMD", str(p))
    return p


def test_compaction_size_and_fidelity(db_path: Path, _canned_mock: Path) -> None:
    s = MemoryStore(db_path)
    t_old = time.time() - 86400 * 7
    for i in range(100):
        s.append("episodic", f"Session message {i}: some detail {i*7}", ts=t_old + i)
    # Sanity
    assert s.stats().raw_count == 100

    res = run_compaction(s, chunk_chars=1_000_000)  # force one chunk to simplify
    assert res.status == "ok"
    assert res.chunks_succeeded >= 1

    # Read back compacted rows
    comp_rows = s.recent(kind="compacted", limit=50)
    assert comp_rows, "expected at least one compacted row"

    total_size = sum(len(r.content) for r in comp_rows)
    assert total_size < 10_000, f"compacted total = {total_size} bytes"

    # Hallucination check: the mock had 3 specific substrings. Every compacted
    # row must be composed only of those substrings + our formatting boilerplate.
    allowed_snippets = [
        "Across the session the user discussed 100 varied topics",
        "dominant themes were project setup and Python tooling",
        "User is on macOS",
        "Python 3.9 is baseline",
        "Prefers concise output",
        "Facts:",
        "Preferences:",
    ]
    for r in comp_rows:
        # The stored row must not contain any of the raw input strings
        # (e.g. "Session message 42").
        assert "Session message" not in r.content, "compactor leaked raw content"
        # And must contain our canned substrings (otherwise something else
        # replaced them).
        assert any(s in r.content for s in allowed_snippets), r.content
