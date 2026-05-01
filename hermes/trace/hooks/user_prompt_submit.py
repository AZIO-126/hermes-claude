#!/usr/bin/env python3
"""UserPromptSubmit hook — sole nudge emitter (SPEC §3.3, revised).

The Stop hook writes a ``nudges/<session>.pending`` marker whenever
its ``NudgeEngine`` decides a nudge should fire. On the *next* user
prompt, this hook consumes the marker, emits the additionalContext
block that Claude Code will splice into the next turn, and flips the
``nudges.delivered`` flag in SQLite so the daemon & reports see
accurate delivery counts.

Why UPS and not Stop? Claude Code's hook schema only accepts
``hookSpecificOutput`` for ``PreToolUse`` / ``UserPromptSubmit`` /
``PostToolUse``. ``Stop`` with that shape fails validation and is
silently dropped. UPS fires right before the next turn begins —
functionally identical to Stop's additionalContext, which itself is
only visible on the next turn.

Optional: if subagent A's memory MCP server is configured via
``HERMES_MEMORY_MCP_CMD`` we also enrich the prompt with a
similar-trace lookup. Integration is via subprocess only (SPEC §12) —
we never import A's code.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from hermes.trace.hooks._runner import run_hook
from hermes.trace.store import TraceStore


def _consume_pending(
    store: TraceStore, session_id: str
) -> Tuple[Optional[str], Optional[int]]:
    """Read + unlink the pending marker, returning ``(message, nudge_id)``.

    The marker is always removed if it exists — we never replay on a
    subsequent turn, even if the dedup check below decides to skip.

    Dedup (defensive, vestigial): pre-2026-04-18, the Stop hook
    preemptively flipped ``delivered=1`` and UPS was the fallback. That
    ordering is reversed now — Stop never claims delivery, UPS does.
    The ``delivered==True`` skip is kept as a belt-and-suspenders
    guard against an odd state where two UPS invocations race on the
    same marker (e.g. marker persisted across a crash).
    """
    pending = store.nudges_dir / f"{session_id}.pending"
    if not pending.exists():
        return (None, None)
    try:
        raw = pending.read_text(encoding="utf-8").strip()
        obj = json.loads(raw) if raw else {}
    except (OSError, json.JSONDecodeError):
        obj = {}
    try:
        pending.unlink()
    except OSError:
        pass
    msg = obj.get("message")
    nudge_id = obj.get("nudge_id")
    if not isinstance(msg, str) or not msg:
        return (None, None)

    # Defensive dedup — see docstring.
    if isinstance(nudge_id, int):
        try:
            rows = store.list_nudges(session_id=session_id, limit=50)
        except Exception:
            rows = []
        for row in rows:
            if row.id == nudge_id and row.delivered:
                return (None, None)
    return (msg, nudge_id if isinstance(nudge_id, int) else None)


def _call_memory_server(prompt: str) -> Optional[str]:
    """Ask A's MCP memory server for similar traces. Non-fatal."""
    raw_cmd = os.environ.get("HERMES_MEMORY_MCP_CMD")
    if not raw_cmd or not prompt:
        return None
    parts = shlex.split(raw_cmd)
    if not parts:
        return None
    try:
        proc = subprocess.run(
            parts,
            input=json.dumps({"op": "similar_traces", "query": prompt}),
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or "").strip()
    return out or None


def _hook_output(context: str) -> str:
    obj = {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": context,
        }
    }
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def body(payload: Dict[str, Any], store: TraceStore) -> Optional[str]:
    session_id = payload.get("session_id") or "<unknown>"
    prompt = payload.get("prompt") or payload.get("user_prompt") or ""

    pieces = []
    pending_msg, pending_nudge_id = _consume_pending(store, session_id)
    if pending_msg:
        pieces.append(pending_msg)

    # Memory integration is opt-in via env var.
    similar = _call_memory_server(prompt if isinstance(prompt, str) else "")
    if similar:
        pieces.append("## Similar past traces (from memory MCP)\n" + similar)

    if not pieces:
        return None

    output = _hook_output("\n\n".join(pieces))

    # We have built the output; mark the nudge delivered now. Ordering
    # choice: mark AFTER we successfully build the string but BEFORE
    # we return it to the runner. If the runner fails to write stdout
    # (rare — BaseException swallowed in _runner) the nudge row is
    # falsely flagged delivered. We accept that vs. the alternative
    # (marking after return) which is not reachable from body().
    if pending_nudge_id is not None:
        try:
            store.mark_delivered(pending_nudge_id, None)
        except Exception as e:
            store.log_error("user_prompt_submit.mark_delivered", e)

    return output


if __name__ == "__main__":
    run_hook(body, "user_prompt_submit")
