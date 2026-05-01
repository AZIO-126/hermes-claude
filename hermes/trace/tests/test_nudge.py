"""Unit tests for the Nudge decision engine (SPEC §5)."""

from __future__ import annotations

import os

import pytest

from hermes.trace.nudge import (
    ERROR_RETRY_CONSECUTIVE,
    ERROR_SESSION_TOTAL,
    NudgeEngine,
    SKILL_NUDGE_INTERVAL,
    SKILL_REVIEW_PROMPT,
    TOOL_SEQUENCE_NUDGE_MIN,
)
from hermes.trace.store import TraceEvent, TraceStore, utc_iso_now


def _seed_tool(store, session_id, tool_name, is_error=False, iters=1):
    """Directly write a tool event + upsert a session row."""
    ts = utc_iso_now()
    store.upsert_session(
        session_id, agent_id=None, agent_type=None, cwd=None, ts=ts,
        is_error=is_error,
    )
    ev = TraceEvent(
        schema_version=1, ts=ts, session_id=session_id, agent_id=None,
        agent_type=None, event="post_tool_use", tool_name=tool_name,
        tool_use_id=None, input_digest="d", input_preview="p",
        response_digest="d", response_preview="p", is_error=is_error,
        duration_ms=None, cwd=None, iters_since_skill_after=iters,
    )
    store.insert_tool_event(ev)


# ---------------------------------------------------------------------
# R1 — skill_review
# ---------------------------------------------------------------------


def test_r1_fires_at_threshold(engine, store):
    for i in range(SKILL_NUDGE_INTERVAL):
        _seed_tool(store, "sess-r1", "Bash", iters=i + 1)
    decision = engine.decide_on_stop("sess-r1")
    assert decision.fire is True
    assert decision.kind == "skill_review"
    assert str(SKILL_NUDGE_INTERVAL) in decision.rule
    assert decision.message == SKILL_REVIEW_PROMPT


def test_r1_does_not_fire_below_threshold(engine, store):
    for i in range(SKILL_NUDGE_INTERVAL - 1):
        _seed_tool(store, "sess-r1b", "Bash", iters=i + 1)
    decision = engine.decide_on_stop("sess-r1b")
    assert decision.fire is False


def test_r1_resets_counter_on_persist(engine, store):
    for i in range(SKILL_NUDGE_INTERVAL):
        _seed_tool(store, "sess-r1c", "Bash", iters=i + 1)
    d = engine.decide_on_stop("sess-r1c")
    engine.persist_nudge("sess-r1c", d)
    sess = store.get_session("sess-r1c")
    assert sess.iters_since_skill == 0


def test_on_post_tool_use_resets_on_skills_write(engine, store):
    # Simulate 5 prior tool events
    for i in range(5):
        _seed_tool(store, "sess-rst", "Bash", iters=i + 1)
    assert store.get_session("sess-rst").iters_since_skill == 5
    engine.on_post_tool_use(
        "sess-rst", "Write",
        {"file_path": "/Users/me/.claude/skills/new-skill/SKILL.md"},
    )
    assert store.get_session("sess-rst").iters_since_skill == 0


def test_on_post_tool_use_does_not_reset_for_random_write(engine, store):
    for i in range(3):
        _seed_tool(store, "sess-nrst", "Bash", iters=i + 1)
    engine.on_post_tool_use(
        "sess-nrst", "Write", {"file_path": "/tmp/other.txt"},
    )
    assert store.get_session("sess-nrst").iters_since_skill == 3


# ---------------------------------------------------------------------
# R2 — tool_sequence
# ---------------------------------------------------------------------


def test_r2_fires_on_multi_tool_workflow(engine, store):
    # Insert oldest to newest: Bash, Read, Edit, Bash, Write
    seq = ["Bash", "Read", "Edit", "Bash", "Write"]
    for i, name in enumerate(seq):
        _seed_tool(store, "sess-r2", name, iters=i + 1)
    d = engine.decide_on_stop("sess-r2")
    assert d.fire is True
    assert d.kind == "tool_sequence"


def test_r2_does_not_fire_single_tool_repeat(engine, store):
    for i in range(6):
        _seed_tool(store, "sess-r2-single", "Grep", iters=i + 1)
    d = engine.decide_on_stop("sess-r2-single")
    assert d.fire is False


def test_r2_does_not_fire_without_write(engine, store):
    seq = ["Bash", "Read", "Grep", "Bash", "Read"]
    for i, name in enumerate(seq):
        _seed_tool(store, "sess-r2-nowrite", name, iters=i + 1)
    d = engine.decide_on_stop("sess-r2-nowrite")
    assert d.fire is False


def test_r2_requires_trailing_non_read_success(engine, store):
    # Last event is a Bash error — should suppress
    seq = [("Bash", False), ("Read", False), ("Edit", False),
           ("Write", False), ("Bash", True)]
    for i, (name, err) in enumerate(seq):
        _seed_tool(store, "sess-r2-err", name, is_error=err, iters=i + 1)
    d = engine.decide_on_stop("sess-r2-err")
    # R3 may fire since there is an error. We accept either r3 or no-fire,
    # but r2 must NOT fire.
    assert d.kind != "tool_sequence"


# ---------------------------------------------------------------------
# R3 — error_pattern
# ---------------------------------------------------------------------


def test_r3_consecutive_errors(engine, store):
    for i in range(ERROR_RETRY_CONSECUTIVE):
        _seed_tool(store, "sess-r3", "Bash", is_error=True, iters=i + 1)
    d = engine.decide_on_stop("sess-r3")
    assert d.fire is True
    assert d.kind == "error_pattern"
    assert "consecutive_errors" in d.rule


def test_r3_session_total_errors(engine, store):
    # Spread errors among tools so the consecutive streak stays short.
    tools = ["Bash", "Read", "Bash", "Grep", "Edit"]
    is_errs = [True, True, False, True, True]
    # Pad with one extra error to ensure we reach ERROR_SESSION_TOTAL (=5)
    tools.append("Bash")
    is_errs.append(True)
    for i, (t, e) in enumerate(zip(tools, is_errs)):
        _seed_tool(store, "sess-r3b", t, is_error=e, iters=i + 1)
    d = engine.decide_on_stop("sess-r3b")
    assert d.fire is True
    assert d.kind == "error_pattern"


def test_r3_does_not_fire_few_errors(engine, store):
    _seed_tool(store, "sess-r3c", "Bash", is_error=True, iters=1)
    _seed_tool(store, "sess-r3c", "Bash", is_error=False, iters=2)
    d = engine.decide_on_stop("sess-r3c")
    assert d.fire is False


# ---------------------------------------------------------------------
# R4 — deferred
# ---------------------------------------------------------------------


@pytest.mark.xfail(reason="R4 (cross-session repeat detection) deferred to v1.1")
def test_r4_repeated_workflow(engine, store):
    d = engine.detect_repeated_workflow("whatever")
    assert d.fire is True


# ---------------------------------------------------------------------
# Sanity on no-session
# ---------------------------------------------------------------------


def test_no_session_returns_no_fire(engine):
    d = engine.decide_on_stop("ghost-session")
    assert d.fire is False
    assert d.rule == "no-session"
