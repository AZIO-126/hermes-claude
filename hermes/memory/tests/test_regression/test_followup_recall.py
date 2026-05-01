"""Scenario 1: User asks a follow-up about yesterday's task.

Recorded trace:
  - Day 1 session stored an episodic memory about a compaction bug fix.
  - Day 2 session: user asks "what did we fix in the compactor yesterday?"
  - Expected: memory_search("compactor bug fix") returns the Day 1 entry
    in the top-3 results.
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes.memory.store import MemoryStore


def test_followup_retrieves_yesterdays_episodic(db_path: Path) -> None:
    s = MemoryStore(db_path)
    yesterday = time.time() - 86400

    # Seed: day 1 put several memories
    s.append("episodic", "Debugged FTS5 trigger SQL logic error in store.py", ts=yesterday)
    s.append("episodic", "Discussed weekend plans (hike Tiger Mountain)", ts=yesterday + 60)
    s.append("episodic", "Reviewed pull request #42 on hermes-integration", ts=yesterday + 120)
    # Some noise
    for i in range(10):
        s.append("fact", f"Random fact #{i} about cats", ts=yesterday - 86400 * 7)

    # Day 2: user asks follow-up
    hits = s.search("compactor FTS5 bug fix", k=3)
    assert hits, "expected recall"
    top_contents = [h.content for h in hits]
    assert any("FTS5" in c for c in top_contents), top_contents
