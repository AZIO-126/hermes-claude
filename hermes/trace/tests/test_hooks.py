"""Hook-script integration tests.

We spawn the actual hook scripts as subprocesses with fixture JSON on
stdin, then assert side effects (JSONL/DB rows, nudges, exit 0).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hermes.trace.nudge import SKILL_NUDGE_INTERVAL
from hermes.trace.store import TraceStore

ROOT = Path(__file__).resolve().parents[3]
HOOKS = ROOT / "hermes" / "trace" / "hooks"


def _run_hook(script_name: str, payload: dict, env_extra=None):
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    env["HERMES_ROOT"] = str(ROOT)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, str(HOOKS / script_name)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )
    return proc


# ---------------------------------------------------------------------
# post_tool_use.py
# ---------------------------------------------------------------------


def test_post_tool_use_appends_rows(trace_home):
    payload = {
        "session_id": "hook-s1",
        "agent_id": "ag",
        "agent_type": "general-purpose",
        "cwd": "/tmp",
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_use_id": "tu1",
        "tool_input": {"command": "echo hi"},
        "tool_response": {"output": "hi", "is_error": False},
    }
    proc = _run_hook("post_tool_use.py", payload,
                      env_extra={"HERMES_TRACE_HOME": str(trace_home)})
    assert proc.returncode == 0, proc.stderr
    # stdout must be empty (cache-safe)
    assert proc.stdout == ""
    store = TraceStore(trace_home)
    rows = store.recent_tool_events("hook-s1")
    store.close()
    assert len(rows) == 1
    assert rows[0][0] == "Bash"


def test_post_tool_use_malformed_stdin_exits_zero(trace_home, tmp_path):
    env = os.environ.copy()
    env["HERMES_TRACE_HOME"] = str(trace_home)
    env["HERMES_ROOT"] = str(ROOT)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, str(HOOKS / "post_tool_use.py")],
        input="this is not json",
        capture_output=True,
        text=True,
        env=env,
        timeout=5,
    )
    assert proc.returncode == 0, proc.stderr
    errors_log = Path(trace_home) / "errors.log"
    assert errors_log.exists()
    assert "post_tool_use" in errors_log.read_text(encoding="utf-8")


def test_post_tool_use_resets_on_skill_edit(trace_home):
    sess = "hook-reset"
    for i in range(3):
        _run_hook(
            "post_tool_use.py",
            {
                "session_id": sess,
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": f"c{i}"},
                "tool_response": {"output": "", "is_error": False},
            },
            env_extra={"HERMES_TRACE_HOME": str(trace_home)},
        )
    store = TraceStore(trace_home)
    assert store.get_session(sess).iters_since_skill == 3
    store.close()

    _run_hook(
        "post_tool_use.py",
        {
            "session_id": sess,
            "hook_event_name": "PostToolUse",
            "tool_name": "Write",
            "tool_input": {"file_path": "/home/me/.claude/commands/x.md",
                            "content": "stuff"},
            "tool_response": {"output": "", "is_error": False},
        },
        env_extra={"HERMES_TRACE_HOME": str(trace_home)},
    )
    store = TraceStore(trace_home)
    assert store.get_session(sess).iters_since_skill == 0
    store.close()


# ---------------------------------------------------------------------
# stop.py
# ---------------------------------------------------------------------


def test_stop_queues_nudge_without_emitting(trace_home):
    """Stop persists the nudge + marker but must NOT emit stdout.

    The hookSpecificOutput-with-hookEventName=Stop shape is rejected
    by Claude Code's schema (the bug this hook was originally fixed
    to avoid). Stop's sole job is now to queue; UserPromptSubmit is
    the sole emitter.
    """
    sess = "hook-stop"
    for i in range(SKILL_NUDGE_INTERVAL):
        _run_hook(
            "post_tool_use.py",
            {
                "session_id": sess,
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": f"c{i}"},
                "tool_response": {"output": "", "is_error": False},
            },
            env_extra={"HERMES_TRACE_HOME": str(trace_home)},
        )
    proc = _run_hook(
        "stop.py",
        {"session_id": sess, "hook_event_name": "Stop"},
        env_extra={"HERMES_TRACE_HOME": str(trace_home)},
    )
    assert proc.returncode == 0, proc.stderr
    # Stop emits NO stdout — it only queues.
    assert proc.stdout == "", (
        f"Stop must not emit hookSpecificOutput, got: {proc.stdout!r}"
    )
    # Nudge row persisted (delivered=0 until UPS runs) + marker written
    store = TraceStore(trace_home)
    nudges = store.list_nudges(session_id=sess)
    assert len(nudges) == 1
    assert not nudges[0].delivered, (
        "Stop must not claim delivery — it cannot emit."
    )
    pending = Path(trace_home, "nudges", f"{sess}.pending")
    assert pending.exists()
    # Marker carries the fully-formatted context (message + suffix)
    marker = json.loads(pending.read_text(encoding="utf-8"))
    assert "Review the conversation above" in marker["message"]
    assert "hermes-trace nudge: kind=skill_review" in marker["message"]
    store.close()


def test_stop_no_nudge_on_short_session(trace_home):
    sess = "hook-stop-short"
    for i in range(2):
        _run_hook(
            "post_tool_use.py",
            {
                "session_id": sess,
                "hook_event_name": "PostToolUse",
                "tool_name": "Read",
                "tool_input": {"file_path": "/tmp/x"},
                "tool_response": {"output": "", "is_error": False},
            },
            env_extra={"HERMES_TRACE_HOME": str(trace_home)},
        )
    proc = _run_hook(
        "stop.py",
        {"session_id": sess, "hook_event_name": "Stop"},
        env_extra={"HERMES_TRACE_HOME": str(trace_home)},
    )
    assert proc.returncode == 0
    assert proc.stdout == ""


# ---------------------------------------------------------------------
# pre_compact.py
# ---------------------------------------------------------------------


def test_pre_compact_exits_zero(trace_home):
    proc = _run_hook(
        "pre_compact.py",
        {"session_id": "pc-s", "hook_event_name": "PreCompact",
          "trigger": "auto"},
        env_extra={"HERMES_TRACE_HOME": str(trace_home)},
    )
    assert proc.returncode == 0
    assert proc.stdout == ""


# ---------------------------------------------------------------------
# user_prompt_submit.py
# ---------------------------------------------------------------------


def test_user_prompt_submit_consumes_pending(trace_home):
    """UPS reads the marker, emits valid schema, marks delivered."""
    from hermes.trace.store import NudgeRow, utc_iso_now

    sess = "ups-s"
    # Seed a real nudge row so UPS has something to mark delivered.
    store = TraceStore(trace_home)
    nid = store.insert_nudge(NudgeRow(
        id=None, session_id=sess, ts=utc_iso_now(),
        kind="skill_review", rule="iters_since_skill>=10",
        payload_json="{}", delivered=False,
    ))
    store.close()

    pending = Path(trace_home) / "nudges" / f"{sess}.pending"
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.write_text(
        json.dumps({"session_id": sess, "nudge_id": nid,
                     "message": "CONSIDER SAVING A SKILL"}),
        encoding="utf-8",
    )
    proc = _run_hook(
        "user_prompt_submit.py",
        {"session_id": sess, "hook_event_name": "UserPromptSubmit",
          "prompt": "hi"},
        env_extra={"HERMES_TRACE_HOME": str(trace_home)},
    )
    assert proc.returncode == 0
    obj = json.loads(proc.stdout.strip())
    # Schema must be valid for Claude Code's hookSpecificOutput.
    assert obj["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "CONSIDER SAVING A SKILL" in obj["hookSpecificOutput"]["additionalContext"]
    # Marker was removed
    assert not pending.exists()
    # UPS flipped delivered=1
    store = TraceStore(trace_home)
    nudges = store.list_nudges(session_id=sess)
    assert len(nudges) == 1
    assert nudges[0].delivered, "UPS must flip delivered after emitting"
    store.close()


def test_user_prompt_submit_no_pending_is_silent(trace_home):
    proc = _run_hook(
        "user_prompt_submit.py",
        {"session_id": "ups-empty", "hook_event_name": "UserPromptSubmit",
          "prompt": "hi"},
        env_extra={"HERMES_TRACE_HOME": str(trace_home)},
    )
    assert proc.returncode == 0
    assert proc.stdout == ""


def test_stop_then_user_prompt_submit_delivers_end_to_end(trace_home):
    """The full Stop→UPS relay: Stop queues, UPS emits schema-valid JSON.

    This is the regression test for the 2026-04-18 hook migration.
    Stop must not emit stdout (the old bug); UPS must emit a
    ``hookSpecificOutput`` with ``hookEventName=UserPromptSubmit`` and
    a non-empty ``additionalContext`` containing the hermes-trace
    suffix. After UPS, the nudge row is flagged delivered.
    """
    sess = "e2e-stop-ups"
    for i in range(SKILL_NUDGE_INTERVAL):
        _run_hook(
            "post_tool_use.py",
            {
                "session_id": sess,
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": f"c{i}"},
                "tool_response": {"output": "", "is_error": False},
            },
            env_extra={"HERMES_TRACE_HOME": str(trace_home)},
        )
    # Stop: silent queuer.
    stop_proc = _run_hook(
        "stop.py",
        {"session_id": sess, "hook_event_name": "Stop"},
        env_extra={"HERMES_TRACE_HOME": str(trace_home)},
    )
    assert stop_proc.returncode == 0
    assert stop_proc.stdout == ""

    # UPS: emits schema-valid JSON.
    ups_proc = _run_hook(
        "user_prompt_submit.py",
        {"session_id": sess, "hook_event_name": "UserPromptSubmit",
          "prompt": "any next turn"},
        env_extra={"HERMES_TRACE_HOME": str(trace_home)},
    )
    assert ups_proc.returncode == 0
    obj = json.loads(ups_proc.stdout.strip())
    # Claude Code schema assertions (see hook docs): hookSpecificOutput
    # allows hookEventName in {PreToolUse, UserPromptSubmit, PostToolUse}
    # and requires additionalContext when emitted.
    assert set(obj.keys()) == {"hookSpecificOutput"}
    hso = obj["hookSpecificOutput"]
    assert hso["hookEventName"] == "UserPromptSubmit"
    assert isinstance(hso["additionalContext"], str)
    assert hso["additionalContext"], "additionalContext must be non-empty"
    assert "Review the conversation above" in hso["additionalContext"]
    assert "hermes-trace nudge: kind=skill_review" in hso["additionalContext"]

    # Nudge row flipped delivered=1 by UPS.
    store = TraceStore(trace_home)
    nudges = store.list_nudges(session_id=sess)
    assert len(nudges) == 1
    assert nudges[0].delivered
    # Marker consumed.
    assert not Path(trace_home, "nudges", f"{sess}.pending").exists()
    store.close()


def test_user_prompt_submit_skips_already_delivered(trace_home):
    """Defensive dedup: if a marker somehow points at a nudge whose
    ``delivered`` flag is already ``1`` (e.g. two UPS invocations
    racing on the same marker, or a stale marker persisted across a
    crash), UPS must drop it silently and still unlink the marker so
    it can never replay.

    NB: in the new Stop/UPS architecture Stop never flips ``delivered``,
    so this code path is rarely hit in practice — but the guard is
    kept intentionally; this test pins it.
    """
    from hermes.trace.store import NudgeRow, utc_iso_now

    sess = "ups-dedup"
    store = TraceStore(trace_home)
    nid = store.insert_nudge(NudgeRow(
        id=None, session_id=sess, ts=utc_iso_now(),
        kind="skill_review", rule="R1",
        payload_json="{}", delivered=False,
    ))
    store.mark_delivered(nid, None)
    store.close()

    pending = Path(trace_home) / "nudges" / f"{sess}.pending"
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.write_text(
        json.dumps({"session_id": sess, "nudge_id": nid,
                     "message": "CONSIDER SAVING A SKILL"}),
        encoding="utf-8",
    )

    proc = _run_hook(
        "user_prompt_submit.py",
        {"session_id": sess, "hook_event_name": "UserPromptSubmit",
          "prompt": "hi"},
        env_extra={"HERMES_TRACE_HOME": str(trace_home)},
    )
    assert proc.returncode == 0
    # Silent — delivered=1 means the nudge was already emitted.
    assert proc.stdout == ""
    # Marker still consumed so it can never replay
    assert not pending.exists()
