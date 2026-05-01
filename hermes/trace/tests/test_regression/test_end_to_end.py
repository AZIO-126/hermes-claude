"""End-to-end regression scenarios (SPEC §17).

Each test models an entire session's worth of hook invocations and
asserts the resulting system state, not just individual modules.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hermes.trace.nudge import (
    ERROR_RETRY_CONSECUTIVE,
    SKILL_NUDGE_INTERVAL,
    TOOL_SEQUENCE_NUDGE_MIN,
)
from hermes.trace.store import TraceStore


ROOT = Path(__file__).resolve().parents[4]
HOOKS = ROOT / "hermes" / "trace" / "hooks"


def _run(script, payload, env_extra):
    env = os.environ.copy()
    env.update(env_extra)
    env["HERMES_ROOT"] = str(ROOT)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, str(HOOKS / script)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )


# ---------------------------------------------------------------------
# Scenario 1: multi-tool coherent workflow → tool_sequence nudge
# ---------------------------------------------------------------------


def test_scenario1_multi_tool_workflow(tmp_path, monkeypatch):
    home = tmp_path / "home"
    env = {"HERMES_TRACE_HOME": str(home)}
    sess = "e2e-s1"
    seq = [
        ("Bash", {"command": "git clone https://example/repo"}),
        ("Read", {"file_path": "/tmp/repo/README.md"}),
        ("Edit", {"file_path": "/tmp/repo/src.py"}),
        ("Bash", {"command": "pytest -q"}),
        ("Write", {"file_path": "/tmp/repo/new.py"}),
    ]
    for (tool, inp) in seq:
        r = _run(
            "post_tool_use.py",
            {
                "session_id": sess,
                "hook_event_name": "PostToolUse",
                "tool_name": tool,
                "tool_input": inp,
                "tool_response": {"output": "ok", "is_error": False},
            },
            env,
        )
        assert r.returncode == 0, r.stderr

    r = _run("stop.py",
             {"session_id": sess, "hook_event_name": "Stop"}, env)
    assert r.returncode == 0, r.stderr
    # Post-migration contract: Stop is silent (cannot emit valid
    # hookSpecificOutput), UPS emits on the next prompt.
    assert r.stdout == ""

    store = TraceStore(home)
    nudges = store.list_nudges(session_id=sess)
    assert len(nudges) == 1
    assert nudges[0].kind == "tool_sequence"
    assert not nudges[0].delivered
    store.close()

    # UPS relays it on the next user prompt.
    r2 = _run(
        "user_prompt_submit.py",
        {"session_id": sess, "hook_event_name": "UserPromptSubmit",
          "prompt": "next"},
        env,
    )
    assert r2.returncode == 0, r2.stderr
    obj = json.loads(r2.stdout.strip())
    assert obj["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "additionalContext" in obj["hookSpecificOutput"]
    assert "tool_sequence" in obj["hookSpecificOutput"]["additionalContext"]

    store = TraceStore(home)
    nudges = store.list_nudges(session_id=sess)
    assert nudges[0].delivered
    store.close()


# ---------------------------------------------------------------------
# Scenario 2: repeated errors → error_pattern nudge
# ---------------------------------------------------------------------


def test_scenario2_error_retry_pattern(tmp_path):
    home = tmp_path / "home"
    env = {"HERMES_TRACE_HOME": str(home)}
    sess = "e2e-s2"
    for i in range(ERROR_RETRY_CONSECUTIVE):
        r = _run(
            "post_tool_use.py",
            {
                "session_id": sess,
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": f"pytest run {i}"},
                "tool_response": {"output": "FAILED", "is_error": True,
                                    "exit_code": 1},
            },
            env,
        )
        assert r.returncode == 0

    r = _run("stop.py",
             {"session_id": sess, "hook_event_name": "Stop"}, env)
    assert r.returncode == 0
    # Post-migration: Stop queues silently.
    assert r.stdout == ""
    store = TraceStore(home)
    nudges = store.list_nudges(session_id=sess)
    assert len(nudges) == 1
    assert nudges[0].kind == "error_pattern"
    assert not nudges[0].delivered
    store.close()

    # UPS relays on next prompt.
    r2 = _run(
        "user_prompt_submit.py",
        {"session_id": sess, "hook_event_name": "UserPromptSubmit",
          "prompt": "go"},
        env,
    )
    assert r2.returncode == 0
    obj = json.loads(r2.stdout.strip())
    assert obj["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "additionalContext" in obj["hookSpecificOutput"]
    assert "error_pattern" in obj["hookSpecificOutput"]["additionalContext"]


# ---------------------------------------------------------------------
# Scenario 3: hook crash must not raise
# ---------------------------------------------------------------------


def test_scenario3_crash_is_contained(tmp_path):
    home = tmp_path / "home"
    env = {"HERMES_TRACE_HOME": str(home)}

    # 1. malformed JSON on stdin
    proc = subprocess.run(
        [sys.executable, str(HOOKS / "post_tool_use.py")],
        input="not-json-at-all",
        capture_output=True,
        text=True,
        env={**os.environ, **env, "HERMES_ROOT": str(ROOT),
             "PYTHONPATH": str(ROOT)},
        timeout=5,
    )
    assert proc.returncode == 0
    assert (home / "errors.log").exists()

    # 2. stop hook with invalid session_id
    proc2 = _run(
        "stop.py",
        {"session_id": None, "hook_event_name": "Stop"},
        env,
    )
    assert proc2.returncode == 0
    # No nudge emission because session_id fell back to "<unknown>"
    # and we never recorded that session.

    # 3. Force DB corruption then hit the hook — must still exit 0.
    db_path = home / "traces.db"
    # Trigger creation so the file exists
    _run(
        "post_tool_use.py",
        {"session_id": "prep", "hook_event_name": "PostToolUse",
          "tool_name": "Bash", "tool_input": {}, "tool_response": {}},
        env,
    )
    assert db_path.exists()
    # Write garbage over the db header
    with db_path.open("r+b") as fh:
        fh.write(b"not-a-sqlite-database" * 10)
    proc3 = _run(
        "post_tool_use.py",
        {"session_id": "postcorrupt",
          "hook_event_name": "PostToolUse", "tool_name": "Bash",
          "tool_input": {"command": "x"},
          "tool_response": {"output": "y", "is_error": False}},
        env,
    )
    assert proc3.returncode == 0
    # The errors log captured the corruption.
    err_text = (home / "errors.log").read_text(encoding="utf-8")
    assert "post_tool_use" in err_text
