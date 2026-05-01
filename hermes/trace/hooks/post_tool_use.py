#!/usr/bin/env python3
"""PostToolUse hook — trace collector.

Claude Code fires this after every successful tool invocation. We:

1. Normalize the payload into a TraceEvent (SPEC §4.1).
2. Upsert the session row, incrementing ``iters_since_skill``
   (Hermes ``run_agent.py:8653-8658``).
3. Append JSONL (rotate at 10 MB) and write the SQLite row.
4. Reset the counter if the tool call was itself a skill/command edit
   (Hermes ``run_agent.py:7466-7467``).
5. Emit empty stdout — cache-safe (SPEC §7).

Never raises — any internal error is swallowed via
``_runner.run_hook``.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from hermes.trace.hooks._runner import run_hook
from hermes.trace.nudge import NudgeEngine
from hermes.trace.store import TraceStore, build_trace_event, utc_iso_now


def body(payload: Dict[str, Any], store: TraceStore) -> Optional[str]:
    session_id = payload.get("session_id") or "<unknown>"
    tool_name = payload.get("tool_name") or "<unknown>"
    tool_input = payload.get("tool_input") or {}
    ts = utc_iso_now()
    tool_response = payload.get("tool_response") or {}
    is_error = bool(
        (isinstance(tool_response, dict) and tool_response.get("is_error"))
        or (isinstance(tool_response, dict) and tool_response.get("error"))
    )
    sess = store.upsert_session(
        session_id,
        agent_id=payload.get("agent_id"),
        agent_type=payload.get("agent_type"),
        cwd=payload.get("cwd"),
        ts=ts,
        is_error=is_error,
    )
    event = build_trace_event(
        hook_payload=payload,
        iters_since_skill_after=sess.iters_since_skill,
    )
    event.ts = ts  # keep session/event timestamps aligned

    # Persist — JSONL first (cheaper, survives SQLite locking), then DB.
    try:
        store.append_jsonl(event.to_jsonl())
    except Exception as e:
        store.log_error("post_tool_use.append_jsonl", e)

    try:
        store.insert_tool_event(event)
    except Exception as e:
        store.log_error("post_tool_use.insert_tool_event", e)

    # Counter reset on skill/command edits.
    try:
        NudgeEngine(store).on_post_tool_use(session_id, tool_name, tool_input)
    except Exception as e:
        store.log_error("post_tool_use.nudge_reset", e)

    # Cache-safe: empty stdout.
    return None


if __name__ == "__main__":
    run_hook(body, "post_tool_use")
