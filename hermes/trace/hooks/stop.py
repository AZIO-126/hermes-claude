#!/usr/bin/env python3
"""Stop hook — session-summary aggregator + nudge queuer.

On turn end, we:

1. Roll up ``sessions.summary_json`` from the current row + last N
   tool events.
2. Ask the Nudge engine (SPEC §5) whether this Stop warrants a nudge.
3. If yes, persist a ``nudges`` row (delivered=0) and write a
   ``nudges/<session>.pending`` marker carrying the fully-formatted
   context string that UserPromptSubmit will inject on the next turn.

Historical note (fixed 2026-04-18): this hook used to emit
``{"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext":
...}}`` directly. Claude Code's hook schema only accepts
``hookSpecificOutput`` for ``PreToolUse`` / ``UserPromptSubmit`` /
``PostToolUse`` — ``Stop`` is NOT a valid ``hookEventName`` in that
nested object, so every emission failed schema validation and was
silently dropped. Nudge delivery now lives exclusively in
``user_prompt_submit.py``; this hook is the queuer, UPS is the emitter.
The additionalContext that Stop would have produced would only have
been visible on the *next* turn anyway (Stop-hook context injection is
deferred), so the user-facing timing is unchanged.

Cache safety (SPEC §7): this hook emits no stdout, so it cannot
invalidate the prompt cache.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from hermes.trace.hooks._runner import run_hook
from hermes.trace.nudge import NudgeEngine
from hermes.trace.store import TraceStore, utc_iso_now


def _build_summary(store: TraceStore, session_id: str) -> Dict[str, Any]:
    sess = store.get_session(session_id)
    recent = store.recent_tool_events(session_id, limit=30)
    by_tool: Dict[str, int] = {}
    errors = 0
    for (name, is_err, _ts) in recent:
        by_tool[name] = by_tool.get(name, 0) + 1
        if is_err:
            errors += 1
    summary = {
        "session_id": session_id,
        "tool_call_count": sess.tool_call_count if sess else 0,
        "error_count": sess.error_count if sess else 0,
        "iters_since_skill": sess.iters_since_skill if sess else 0,
        "last_30_by_tool": dict(sorted(by_tool.items())),
        "recent_errors_in_tail": errors,
        "updated_at": utc_iso_now(),
    }
    return summary


def _format_context(message: str, kind: str, rule: str) -> str:
    """Build the additionalContext string the model will see next turn.

    Kept stable (deterministic suffix, sorted via the single trailing
    line) so the prompt-cache in Claude Code is not perturbed beyond
    the nudge payload itself.
    """
    return "\n".join(
        [
            message,
            "",
            f"(hermes-trace nudge: kind={kind} rule={rule})",
        ]
    )


def _write_pending_marker(
    store: TraceStore,
    session_id: str,
    context: str,
    nudge_id: int,
) -> str:
    """Write a pending file so UserPromptSubmit can deliver the nudge.

    ``context`` is the fully-formatted string (message + suffix) that
    UPS will inject verbatim — UPS does not re-format.
    """
    pending = store.nudges_dir / f"{session_id}.pending"
    payload = {
        "session_id": session_id,
        "nudge_id": nudge_id,
        "message": context,
        "ts": utc_iso_now(),
    }
    try:
        pending.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    except OSError:
        return ""
    return str(pending)


def body(payload: Dict[str, Any], store: TraceStore) -> Optional[str]:
    session_id = payload.get("session_id") or "<unknown>"
    # Record summary regardless of nudge outcome.
    summary = _build_summary(store, session_id)
    try:
        store.set_summary(session_id, summary)
    except Exception as e:
        store.log_error("stop.set_summary", e)

    engine = NudgeEngine(store)
    try:
        decision = engine.decide_on_stop(session_id)
    except Exception as e:
        store.log_error("stop.decide", e)
        return None

    if not decision.fire:
        return None

    try:
        nudge_id = engine.persist_nudge(session_id, decision)
    except Exception as e:
        store.log_error("stop.persist_nudge", e)
        return None

    # Queue the nudge for UserPromptSubmit. We leave ``delivered=0`` —
    # UPS will flip it once it actually emits the additionalContext
    # successfully. This inversion (vs. the pre-2026-04-18 preemptive
    # mark_delivered) is deliberate: Stop cannot deliver, so Stop must
    # not claim delivery.
    context = _format_context(decision.message, decision.kind, decision.rule)
    try:
        _write_pending_marker(store, session_id, context, nudge_id)
    except Exception as e:
        store.log_error("stop.marker", e)

    # No stdout — Stop never emits hookSpecificOutput (schema invalid).
    return None


if __name__ == "__main__":
    run_hook(body, "stop")
