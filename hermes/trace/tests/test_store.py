"""Unit tests for the trace store (JSONL + SQLite)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from hermes.trace.store import (
    ROTATE_THRESHOLD_BYTES,
    TraceStore,
    build_trace_event,
    default_trace_home,
    iter_jsonl,
    utc_iso_now,
)


def _fake_payload(session_id="s1", tool_name="Bash", input_="echo hi",
                  output_="hi", is_error=False, tool_use_id="t1"):
    return {
        "session_id": session_id,
        "agent_id": "a1",
        "agent_type": "general-purpose",
        "cwd": os.path.expanduser("~/project"),
        "hook_event_name": "PostToolUse",
        "tool_name": tool_name,
        "tool_use_id": tool_use_id,
        "tool_input": {"command": input_} if tool_name == "Bash" else input_,
        "tool_response": {"output": output_, "is_error": is_error},
    }


def test_append_jsonl_creates_file(store):
    p = store.append_jsonl('{"schema_version": 1, "hello": "world"}')
    assert p.exists()
    rows = list(iter_jsonl(p))
    assert rows == [{"schema_version": 1, "hello": "world"}]


def test_build_trace_event_redacts_home_and_truncates(store, monkeypatch):
    home = os.path.expanduser("~")
    payload = _fake_payload(
        input_=f"ls {home}/secret",
        output_="x" * 2000,
    )
    ev = build_trace_event(hook_payload=payload, iters_since_skill_after=1)
    assert "~" in ev.input_preview
    assert home not in ev.input_preview
    assert len(ev.response_preview) <= 512 + len("...<truncated>")
    # Digest is stable against the raw bytes
    assert ev.response_digest.startswith("sha256:")


def test_secret_redaction(store):
    payload = _fake_payload(
        input_="curl -H 'Authorization: Bearer sk-abcdefg1234567890'",
        output_="api_key=secretvalue123",
    )
    ev = build_trace_event(hook_payload=payload, iters_since_skill_after=0)
    assert "sk-abcdefg1234567890" not in ev.input_preview
    assert "secretvalue123" not in ev.response_preview


def test_upsert_session_counts_increments(store):
    ts = utc_iso_now()
    s1 = store.upsert_session("sX", agent_id="a", agent_type="t", cwd=None,
                              ts=ts, is_error=False)
    s2 = store.upsert_session("sX", agent_id="a", agent_type="t", cwd=None,
                              ts=ts, is_error=True)
    assert s1.tool_call_count == 1
    assert s2.tool_call_count == 2
    assert s2.error_count == 1
    assert s2.iters_since_skill == 2


def test_reset_iters_since_skill(store):
    ts = utc_iso_now()
    store.upsert_session("sY", agent_id=None, agent_type=None, cwd=None,
                         ts=ts, is_error=False)
    store.upsert_session("sY", agent_id=None, agent_type=None, cwd=None,
                         ts=ts, is_error=False)
    store.reset_iters_since_skill("sY")
    sess = store.get_session("sY")
    assert sess.iters_since_skill == 0
    # but tool_call_count preserved
    assert sess.tool_call_count == 2


def test_insert_and_query_tool_events(store):
    ts = utc_iso_now()
    store.upsert_session("sZ", agent_id=None, agent_type=None, cwd=None,
                         ts=ts, is_error=False)
    for i in range(3):
        payload = _fake_payload(session_id="sZ", tool_use_id=f"t{i}",
                                input_=f"cmd-{i}")
        ev = build_trace_event(hook_payload=payload, iters_since_skill_after=i)
        store.insert_tool_event(ev)
    rows = store.recent_tool_events("sZ", limit=10)
    assert len(rows) == 3
    # newest-first
    assert rows[0][0] == "Bash"


def test_jsonl_rotation(store, trace_home, monkeypatch):
    # threshold is 2048 bytes per conftest
    big_line = json.dumps({"x": "y" * 500})
    # Write enough bytes to cross the threshold at least once
    for _ in range(12):
        store.append_jsonl(big_line)
    files = sorted(Path(trace_home, "jsonl").glob("*.jsonl"))
    # We should have at least one rotated file present
    rotated = [f for f in files if "-" in f.stem]
    assert len(rotated) >= 1, f"expected rotation, got {files}"


def test_error_log_never_raises(store):
    # Even with weird exception contents we should just append.
    try:
        raise RuntimeError("boom \x00 with \x1b[31m control bytes")
    except RuntimeError as e:
        store.log_error("test", e)
    assert store.errors_log.exists()
    content = store.errors_log.read_text(encoding="utf-8")
    assert "RuntimeError" in content


def test_iter_jsonl_skips_malformed(tmp_path):
    path = tmp_path / "x.jsonl"
    path.write_text(
        '{"ok": 1}\n'
        'garbage not json\n'
        '{"ok": 2}\n',
        encoding="utf-8",
    )
    rows = list(iter_jsonl(path))
    assert rows == [{"ok": 1}, {"ok": 2}]


def test_default_trace_home_respects_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_TRACE_HOME", str(tmp_path / "abc"))
    assert default_trace_home() == tmp_path / "abc"
