"""Tests for the skill candidate synthesizer."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from hermes.trace.nudge import NudgeEngine, SKILL_REVIEW_PROMPT
from hermes.trace.store import NudgeRow, TraceEvent, utc_iso_now
from hermes.trace.synth import (
    MAX_DRAFT_BYTES,
    MAX_NAME_LEN,
    build_frontmatter,
    slug_from_names,
    synthesize,
)


def _insert_events(store, sid, names_newest_last):
    for i, name in enumerate(names_newest_last):
        ts = utc_iso_now()
        store.upsert_session(sid, agent_id=None, agent_type=None, cwd=None,
                             ts=ts, is_error=False)
        ev = TraceEvent(
            schema_version=1, ts=ts, session_id=sid, agent_id=None,
            agent_type=None, event="post_tool_use", tool_name=name,
            tool_use_id=None, input_digest="", input_preview="",
            response_digest="", response_preview="", is_error=False,
            duration_ms=None, cwd=None, iters_since_skill_after=i + 1,
        )
        store.insert_tool_event(ev)


def _make_nudge(store, sid, kind="skill_review", rule="test"):
    nid = store.insert_nudge(NudgeRow(
        id=None, session_id=sid, ts=utc_iso_now(), kind=kind, rule=rule,
        payload_json=json.dumps({"distinct": ["Bash", "Edit", "Read"]}),
        delivered=False, synth_file=None,
    ))
    rows = store.list_nudges(session_id=sid)
    for r in rows:
        if r.id == nid:
            return r
    raise RuntimeError("nudge not found")


def test_slug_from_names_clamps_and_sanitizes():
    name = slug_from_names(["Bash", "Read", "Edit", "Write"])
    assert name == "bash-read-edit"
    assert len(name) < MAX_NAME_LEN


def test_slug_fallback_on_empty():
    name = slug_from_names([], fallback="auto-skill")
    assert name == "auto-skill"


def test_build_frontmatter_structure():
    fm = build_frontmatter(name="my-skill", description="desc", nudge_id=42)
    assert fm.startswith("---\n")
    assert fm.endswith("\n---")
    assert "name: my-skill" in fm
    assert "nudge_id: 42" in fm
    assert "platforms: [macos, linux]" in fm


def test_synthesize_rule_mode_writes_draft(store):
    _insert_events(store, "sid-rule", ["Bash", "Read", "Edit"])
    nudge = _make_nudge(store, "sid-rule", kind="skill_review")
    result = synthesize(store=store, nudge=nudge, mode="rule")
    assert result.mode == "rule"
    assert result.path.exists()
    content = result.path.read_text(encoding="utf-8")
    assert "---" in content
    assert "source: auto-synth" in content
    # Observed tools ended up in the body
    assert "Edit" in content or "Bash" in content


def test_synthesize_llm_mode_uses_fake_claude(store, fake_claude):
    _insert_events(store, "sid-llm", ["Bash", "Edit"])
    nudge = _make_nudge(store, "sid-llm", kind="tool_sequence")
    result = synthesize(store=store, nudge=nudge, mode="llm")
    assert result.mode == "llm"
    content = result.path.read_text(encoding="utf-8")
    assert "Synthesized draft body" in content
    # Frontmatter still ours, not LLM's
    assert "source: auto-synth" in content


def test_synthesize_llm_falls_back_when_claude_missing(store, monkeypatch):
    monkeypatch.setenv("HERMES_CLAUDE_CMD", "/nonexistent/binary-xyz")
    _insert_events(store, "sid-fb", ["Bash"])
    nudge = _make_nudge(store, "sid-fb")
    result = synthesize(store=store, nudge=nudge, mode="llm")
    assert result.mode == "rule"  # fell back
    assert result.path.exists()


def test_synthesize_size_cap(store, monkeypatch, tmp_path):
    # Force an enormous LLM body — we should truncate.
    big_script = tmp_path / "big.sh"
    big_script.write_text(
        "#!/bin/sh\n"
        "python3 -c 'print(\"x\" * 40000)'\n",
        encoding="utf-8",
    )
    big_script.chmod(0o755)
    monkeypatch.setenv("HERMES_CLAUDE_CMD", str(big_script))

    _insert_events(store, "sid-big", ["Bash"])
    nudge = _make_nudge(store, "sid-big")
    result = synthesize(store=store, nudge=nudge, mode="llm")
    assert result.bytes_written <= MAX_DRAFT_BYTES
    content = result.path.read_text(encoding="utf-8")
    assert "truncated" in content


def test_synthesize_handles_nonzero_claude_exit(store, tmp_path, monkeypatch):
    fail_script = tmp_path / "fail.sh"
    fail_script.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    fail_script.chmod(0o755)
    monkeypatch.setenv("HERMES_CLAUDE_CMD", str(fail_script))

    _insert_events(store, "sid-fail", ["Bash"])
    nudge = _make_nudge(store, "sid-fail")
    result = synthesize(store=store, nudge=nudge, mode="llm")
    assert result.mode == "rule"
    assert result.path.exists()
