"""E3 — Evolution daemon end-to-end via CLI subprocess.

Exercise the full daemon pipeline from OUTSIDE the process (as a
cron/systemd job would):

  1. Seed a tmp skills root with a minimally-worded skill.
  2. Seed a tmp `traces` DB with task traces for that skill (the
     evolution eval samples from the `traces` table, NOT from the
     trace subsystem's `tool_events` table -- that's by design; eval
     sees pre-labelled success/edge-case tags).
  3. Install a cycling mock `claude --print` (via HERMES_CLAUDE_CMD)
     that returns an improved skill first, then alternating
     orig/mutant/judge responses.
  4. Invoke `python -m hermes.evolution.cli run` as a subprocess.
  5. Assert:
        - exit code 0
        - JSON report on stdout parses and lists the skill processed
        - a proposal directory appeared under the tmp proposals root
        - the proposal contains a non-trivial diff and EVAL.json

This complements the existing `evolution/tests/test_regression/
test_end_to_end.py` (which imports `daemon_run()` directly) by
hitting the ACTUAL CLI argparse surface + subprocess wiring --
catches regressions that pure-library tests would miss.
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from typing import List

import pytest

HERMES_ROOT = Path(__file__).resolve().parents[2]


STUB_SKILL = """---
name: e3-stub-skill
description: A deliberately minimal skill used for E3 integration testing
---

# E3 Stub Skill

This skill handles the canonical "do the thing" workflow.

## Steps
1. Read the user's request.
2. Do the thing.
3. Report back what was done.

## Notes
Reference skill for the evolution daemon end-to-end integration test.
Intentionally leaves room for improvement (no verification step).
"""


IMPROVED_SKILL = """---
name: e3-stub-skill
description: A deliberately minimal skill used for E3 integration testing
---

# E3 Stub Skill

This skill handles the canonical "do the thing" workflow.

## Steps
1. Read the user's request carefully.
2. Do the thing.
3. Verify the result matches the request.
4. Report back what was done, including any verification findings.

## Notes
Reference skill for the evolution daemon end-to-end integration test.
"""


def _make_trace_db(db_path: Path, skill_name: str, n: int = 4, with_edge: bool = True) -> None:
    """Seed the `traces` table the daemon consumes."""
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE traces (id INTEGER PRIMARY KEY, ts TEXT, session_id TEXT, "
        "skill_name TEXT, task_input TEXT, tool_name TEXT, tool_input TEXT, "
        "tool_output TEXT, success INTEGER, tags TEXT)"
    )
    for i in range(n):
        tag = "edge_case" if with_edge and i == n - 1 else ""
        conn.execute(
            "INSERT INTO traces (skill_name, task_input, success, tags) VALUES (?, ?, ?, ?)",
            (skill_name, f"please do task number {i} with care and attention", 1, tag),
        )
    conn.commit()
    conn.close()


def _cycling_mock_claude(tmp_path: Path, responses: List[str], name: str = "cycle.sh") -> Path:
    """Build a shell script that returns the Nth response on Nth call.

    Uses record-separator (0x1e) to encode responses so they can safely
    contain newlines and JSON.
    """
    counter = tmp_path / f"{name}.counter"
    counter.write_text("0")
    resp_file = tmp_path / f"{name}.responses"
    resp_file.write_text("\x1e".join(responses))
    script = tmp_path / name
    script.write_text(
        "#!/bin/bash\n"
        f"""python3 -c "
import sys
data = open(r'{resp_file}').read()
parts = data.split('\\x1e')
idx = int(open(r'{counter}').read().strip())
sys.stdout.write(parts[idx % len(parts)])
open(r'{counter}', 'w').write(str(idx + 1))
"
"""
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


def _build_response_sequence() -> List[str]:
    """Feed enough responses for the edit operator + 4 trace evaluations."""
    responses: List[str] = []
    # First mutate call -> improved skill
    responses.append(IMPROVED_SKILL)
    # 4 trace-pair evaluations × 4 calls each (simulate_orig, simulate_mut,
    # judge_forward, judge_swapped)
    for _ in range(4):
        responses.append("original response: did the thing")
        responses.append("mutant response: did the thing carefully and verified")
        responses.append('{"winner": "B", "reason": "mutant more thorough"}')
        responses.append('{"winner": "A", "reason": "mutant more thorough"}')
    # Remaining operators return empty -> fail silently
    for _ in range(40):
        responses.append("")
    return responses


def test_e3_daemon_cli_writes_proposal(tmp_path):
    """Full CLI subprocess round-trip: seed → run → proposal dir exists."""
    # --- setup ---
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    (skills_root / "e3-stub-skill.md").write_text(STUB_SKILL)

    commands_root = tmp_path / "commands"
    commands_root.mkdir()  # empty, but must exist

    trace_db = tmp_path / "traces.db"
    _make_trace_db(trace_db, "e3-stub-skill", n=4, with_edge=True)

    proposals_root = tmp_path / "proposals"
    budget_log = tmp_path / "budget.jsonl"

    mock_claude = _cycling_mock_claude(tmp_path, _build_response_sequence(), "e3_claude.sh")

    env = {
        **os.environ,
        "HERMES_CLAUDE_CMD": str(mock_claude),
        "PYTHONPATH": str(HERMES_ROOT),
    }

    # --- invoke the CLI ---
    r = subprocess.run(
        [
            sys.executable, "-m", "hermes.evolution.cli", "run",
            "--skills-root", str(skills_root),
            "--commands-root", str(commands_root),
            "--trace-db", str(trace_db),
            "--proposals-root", str(proposals_root),
            "--budget", "tokens=10000000,time=600,calls=500",
            "--max-skills", "1",
            "--seed", "42",
            "--timeout", "10",
            "--log", str(budget_log),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert r.returncode == 0, f"daemon cli failed rc={r.returncode}\nstdout={r.stdout}\nstderr={r.stderr}"

    # --- parse stdout report ---
    report = json.loads(r.stdout)
    assert "skills_processed" in report, f"report missing skills_processed: {report}"
    assert len(report["skills_processed"]) >= 1, f"no skills processed: {report}"
    sk = report["skills_processed"][0]
    assert sk["skill_name"] == "e3-stub-skill"

    # --- proposal directory appeared ---
    assert proposals_root.exists(), "proposals root not created"
    prop_dirs = [p for p in proposals_root.iterdir() if p.is_dir()]
    assert prop_dirs, (
        f"no proposal directories under {proposals_root}; "
        f"dir contents={list(proposals_root.iterdir())} report={report}"
    )

    # --- inspect a proposal ---
    prop_dir = prop_dirs[0]
    children = {p.name for p in prop_dir.iterdir()}
    # Required artefacts (per proposals.py): original, mutant, eval, summary
    expected = {"ORIGINAL.md", "MUTANT.md", "EVAL.json"}
    missing = expected - children
    assert not missing, f"proposal missing files {missing}: found {children}"

    # Mutant must actually differ from original
    original_text = (prop_dir / "ORIGINAL.md").read_text()
    mutant_text = (prop_dir / "MUTANT.md").read_text()
    assert original_text != mutant_text, "mutant identical to original — no proposal should have been written"
    assert "Verify" in mutant_text or "verify" in mutant_text, (
        f"expected mutant to include the verification step; got:\n{mutant_text[:400]}"
    )

    # EVAL.json is well-formed and has the expected axes
    eval_data = json.loads((prop_dir / "EVAL.json").read_text())
    assert "axes" in eval_data
    axes = eval_data["axes"]
    assert "task_success_rate" in axes
    # Judge gave B then A (flipped to neutral direction) -> judge is reliable
    assert eval_data.get("judge_unreliable") is False, (
        f"judge falsely flagged as unreliable: {eval_data}"
    )


def test_e3_daemon_cli_no_traces_skips_skill(tmp_path):
    """Skill with no traces in the DB -> daemon skips it cleanly, exits 0."""
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    (skills_root / "lonely-skill.md").write_text(
        STUB_SKILL.replace("e3-stub-skill", "lonely-skill")
    )

    commands_root = tmp_path / "commands"
    commands_root.mkdir()

    trace_db = tmp_path / "traces.db"
    # Empty traces table (skill_name won't match).
    _make_trace_db(trace_db, "some-other-skill", n=2, with_edge=False)

    proposals_root = tmp_path / "proposals"

    # No claude calls expected since eval would be skipped; but provide a
    # mock anyway to catch any accidental invocation.
    mock_claude = _cycling_mock_claude(
        tmp_path,
        ["should not be called"] * 5,
        "e3_lonely_claude.sh",
    )

    env = {
        **os.environ,
        "HERMES_CLAUDE_CMD": str(mock_claude),
        "PYTHONPATH": str(HERMES_ROOT),
    }

    r = subprocess.run(
        [
            sys.executable, "-m", "hermes.evolution.cli", "run",
            "--skills-root", str(skills_root),
            "--commands-root", str(commands_root),
            "--trace-db", str(trace_db),
            "--proposals-root", str(proposals_root),
            "--budget", "tokens=10000000,time=600,calls=500",
            "--max-skills", "1",
            "--seed", "1",
            "--timeout", "5",
        ],
        capture_output=True, text=True, env=env, timeout=30,
    )
    assert r.returncode == 0, f"daemon crashed on no-traces input: {r.stderr}"
    report = json.loads(r.stdout)
    # Skill either isn't in skills_processed, or is with "no traces" note.
    # We just require the daemon didn't fail.
    assert "skills_processed" in report

    # No proposals should have been written.
    if proposals_root.exists():
        prop_dirs = [p for p in proposals_root.iterdir() if p.is_dir()]
        assert not prop_dirs, (
            f"proposals unexpectedly written for skill with no traces: {prop_dirs}"
        )
