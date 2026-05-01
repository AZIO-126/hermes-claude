"""Tests for hermes.memory.bootloader.

The bootloader must be BYTE-DETERMINISTIC for identical DB state. This is
the entire point — Anthropic prompt cache hashes the system prompt prefix
byte-for-byte. If two successive session starts emit different bytes even
though nothing in memory changed, we blow the cache.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from hermes.memory.bootloader import build_payload, emit_hook_output, DEFAULT_CHAR_BUDGET
from hermes.memory.store import MemoryStore


def _seed(db_path: Path) -> MemoryStore:
    s = MemoryStore(db_path)
    s.append("user_profile", "Test User, graduate student in data science")
    s.append("preference", "Prefers concise replies in Chinese unless code")
    s.append("preference", "Uses Python 3.11+ for most work")
    s.append("fact", "Trading options; watches /ES futures")
    s.append("fact", "Car: Tesla Model 3")
    s.append("project_state", "Building hermes-integration for Claude Code")
    s.append("error_resolution", "ModuleNotFoundError: pip install -e .")
    s.append("skill_note", "Always check fcntl availability on Windows")
    s.append("episodic", "Last session: discussed memory MCP design")
    return s


def test_payload_under_budget(db_path: Path) -> None:
    s = _seed(db_path)
    p = build_payload(s)
    assert p.chars_used <= DEFAULT_CHAR_BUDGET
    assert p.items_included >= 5
    assert "Test User" in p.context_text
    assert "Preferences" in p.context_text or "PREFERENCES" in p.context_text


def test_payload_empty_store_is_empty(db_path: Path) -> None:
    s = MemoryStore(db_path)
    p = build_payload(s)
    assert p.context_text == ""
    assert p.items_included == 0


def test_payload_deterministic_bytes(db_path: Path) -> None:
    s = _seed(db_path)
    p1 = emit_hook_output(s)
    p2 = emit_hook_output(s)
    p3 = emit_hook_output(s)
    assert p1 == p2 == p3, "bootloader output must be byte-stable for identical DB state"


def test_payload_hook_output_is_valid_json(db_path: Path) -> None:
    s = _seed(db_path)
    raw = emit_hook_output(s)
    parsed = json.loads(raw)
    assert "hookSpecificOutput" in parsed
    assert parsed["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "additionalContext" in parsed["hookSpecificOutput"]


def test_payload_respects_budget_drops_low_priority(db_path: Path) -> None:
    s = MemoryStore(db_path)
    # Fill with huge low-priority items to force eviction
    for i in range(30):
        s.append("episodic", f"episodic event {i} " + "y" * 200)
    s.append("user_profile", "CRITICAL: name is Test User")
    p = build_payload(s, char_budget=1000)
    assert p.chars_used <= 1000
    # Highest-priority section must survive
    assert "CRITICAL" in p.context_text
    assert p.items_dropped > 0


def test_payload_includes_compacted_first(db_path: Path) -> None:
    s = MemoryStore(db_path)
    # Pre-existing compacted row
    raw_id = s.append("fact", "User loves jazz piano")["id"]
    s.insert_compacted(summary="Summary block about jazz preferences", source_ids=[raw_id])
    s.append("fact", "Another unrelated fact")
    p = build_payload(s)
    idx_comp = p.context_text.find("COMPACTED")
    idx_fact = p.context_text.find("FACTS")
    assert idx_comp != -1 and idx_fact != -1
    assert idx_comp < idx_fact, "compacted memory must come before raw sections"


def test_payload_order_independent_of_insertion_timestamps(db_path: Path) -> None:
    """Rendered order is by id, not ts. Two stores with identical (kind,
    content) in the same insertion order must produce identical bytes even
    if wall-clock timestamps differ."""
    s1 = MemoryStore(db_path)
    s1.append("fact", "A", ts=100.0)
    s1.append("fact", "B", ts=200.0)
    out1 = emit_hook_output(s1)

    # Different DB, same logical inserts but radically different timestamps
    s2 = MemoryStore(db_path.with_suffix(".2.db"))
    s2.append("fact", "A", ts=9_999_999.0)
    s2.append("fact", "B", ts=50.0)
    out2 = emit_hook_output(s2)

    # stats.db_size_bytes likely differs, but context_text must match:
    c1 = json.loads(out1)["hookSpecificOutput"]["additionalContext"]
    c2 = json.loads(out2)["hookSpecificOutput"]["additionalContext"]
    assert c1 == c2
