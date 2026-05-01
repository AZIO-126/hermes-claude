"""Tests for evaluation harness (mocked subprocess)."""

import json
import sqlite3
from pathlib import Path

import pytest

from hermes.evolution.budget import Budget
from hermes.evolution.candidates import Candidate, load_candidate
from hermes.evolution.eval import (
    JudgeVerdict,
    Trace,
    EvalResult,
    evaluate,
    judge_pair,
    parse_judge_verdict,
    sample_traces,
    simulate,
    _looks_like_pii,
)


FIXTURE_DIR = Path(__file__).parent / "fixtures"
FAKE_CLAUDE = FIXTURE_DIR / "fake_claude.sh"


BASE_SKILL = """---
name: base-skill
description: test skill
---

Follow these steps carefully.
"""

MUTANT_SKILL = """---
name: base-skill
description: test skill
---

Follow these steps carefully. Also verify the result.
"""


def _load(tmp_path, text, name):
    p = tmp_path / name
    p.write_text(text)
    return load_candidate(p)


# ---------------------------------------------------------------------------
# parse_judge_verdict
# ---------------------------------------------------------------------------

def test_parse_verdict_A():
    assert parse_judge_verdict('{"winner": "A", "reason": "x"}') == "A"


def test_parse_verdict_B():
    assert parse_judge_verdict('{"winner": "B", "reason": "y"}') == "B"


def test_parse_verdict_tie():
    assert parse_judge_verdict('{"winner": "tie", "reason": "z"}') == "tie"


def test_parse_verdict_with_prose_around():
    raw = 'Here is my verdict:\n{"winner": "A", "reason": "because"}\nThat is all.'
    assert parse_judge_verdict(raw) == "A"


def test_parse_verdict_unparseable():
    assert parse_judge_verdict("I cannot decide.") is None


def test_parse_verdict_invalid_winner():
    assert parse_judge_verdict('{"winner": "neither", "reason": "x"}') is None


# ---------------------------------------------------------------------------
# JudgeVerdict.mutant_win_share
# ---------------------------------------------------------------------------

def test_win_share_mutant_wins_both():
    # forward: B=mutant wins → mutant=1.0
    # swapped: A=mutant wins → mutant=1.0
    v = JudgeVerdict(a_wins_forward="B", a_wins_swapped="A", flipped=False, parse_failure=False)
    assert v.mutant_win_share == 1.0


def test_win_share_original_wins_both():
    v = JudgeVerdict(a_wins_forward="A", a_wins_swapped="B", flipped=False, parse_failure=False)
    assert v.mutant_win_share == 0.0


def test_win_share_mixed_tie():
    # forward: B=mutant (1.0); swapped: B=original (0.0). Non-flipped, but an inconsistent
    # judgement. Average = 0.5.
    v = JudgeVerdict(a_wins_forward="B", a_wins_swapped="B", flipped=True, parse_failure=False)
    assert v.mutant_win_share == 0.5  # flipped → forced to 0.5


def test_win_share_parse_failure():
    v = JudgeVerdict(a_wins_forward=None, a_wins_swapped="A", flipped=False, parse_failure=True)
    assert v.mutant_win_share == 0.5


def test_win_share_tie_forward():
    # forward tie = 0.5; swapped B (mutant) wins = 0.0 (?)
    # swapped: A=mutant B=original → "B" means original wins → mutant = 0.0
    v = JudgeVerdict(a_wins_forward="tie", a_wins_swapped="B", flipped=False, parse_failure=False)
    assert v.mutant_win_share == 0.25  # (0.5 + 0.0) / 2


# ---------------------------------------------------------------------------
# PII scrubbing
# ---------------------------------------------------------------------------

def test_pii_detects_email():
    assert _looks_like_pii("please send to alice@example.com now")


def test_pii_detects_api_key():
    assert _looks_like_pii("use api key sk-abc1234567890defghijklmn for auth")


def test_pii_ignores_normal_text():
    assert not _looks_like_pii("please refactor the main function to handle edge cases")


# ---------------------------------------------------------------------------
# sample_traces — SQLite integration (minimal)
# ---------------------------------------------------------------------------

def _make_trace_db(path: Path, rows):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE traces (id INTEGER PRIMARY KEY, ts TEXT, session_id TEXT, "
        "skill_name TEXT, task_input TEXT, tool_name TEXT, tool_input TEXT, "
        "tool_output TEXT, success INTEGER, tags TEXT)"
    )
    for row in rows:
        conn.execute(
            "INSERT INTO traces (skill_name, task_input, success, tags) VALUES (?, ?, ?, ?)",
            row,
        )
    conn.commit()
    conn.close()


def test_sample_traces_db_missing(tmp_path):
    assert sample_traces(tmp_path / "nope.db", "skill") == []


def test_sample_traces_happy_path(tmp_path):
    db = tmp_path / "traces.db"
    _make_trace_db(
        db,
        [
            ("base-skill", "help me refactor this python function please", 1, ""),
            ("base-skill", "debug this test failure in pytest module", 0, "edge_case"),
            ("other-skill", "unrelated", 1, ""),
        ],
    )
    rows = sample_traces(db, "base-skill")
    assert len(rows) == 2
    assert rows[0].skill_name == "base-skill"
    assert any(t.is_edge_case for t in rows)


def test_sample_traces_filters_short_inputs(tmp_path):
    db = tmp_path / "traces.db"
    _make_trace_db(
        db,
        [
            ("base-skill", "hi", 1, ""),
            ("base-skill", "help me with this long enough task please", 1, ""),
        ],
    )
    rows = sample_traces(db, "base-skill")
    assert len(rows) == 1
    assert "help me" in rows[0].task_input


def test_sample_traces_filters_pii(tmp_path):
    db = tmp_path / "traces.db"
    _make_trace_db(
        db,
        [
            ("base-skill", "my email is user@example.com please send here", 1, ""),
            ("base-skill", "help me with this normal task input here please", 1, ""),
        ],
    )
    rows = sample_traces(db, "base-skill")
    assert len(rows) == 1
    assert "example.com" not in rows[0].task_input


# ---------------------------------------------------------------------------
# simulate()
# ---------------------------------------------------------------------------

def test_simulate_returns_stdout(tmp_path, monkeypatch):
    c = _load(tmp_path, BASE_SKILL, "s.md")
    monkeypatch.setenv("HERMES_CLAUDE_CMD", str(FAKE_CLAUDE))
    monkeypatch.setenv("FAKE_CLAUDE_RESPONSE", "step 1 done. step 2 done.")
    b = Budget(max_tokens=100000, max_seconds=60, max_calls=100)
    out = simulate(c, "do a task", budget=b)
    assert out == "step 1 done. step 2 done."


def test_simulate_budget_exhausted_returns_none(tmp_path, monkeypatch):
    c = _load(tmp_path, BASE_SKILL, "s.md")
    monkeypatch.setenv("HERMES_CLAUDE_CMD", str(FAKE_CLAUDE))
    monkeypatch.setenv("FAKE_CLAUDE_RESPONSE", "output")
    b = Budget(max_tokens=1, max_seconds=60, max_calls=100)
    b.charge(prompt_len=10000, response_len=10000, seconds=0.1)
    assert simulate(c, "do", budget=b) is None


# ---------------------------------------------------------------------------
# judge_pair()
# ---------------------------------------------------------------------------

class _JudgeMocker:
    """Writes a response file that responds differently based on call count,
    cycling through provided verdicts. fake_claude.sh reads FAKE_CLAUDE_RESPONSE
    directly so we need a more flexible mock — a tiny Python script."""
    def __init__(self, tmp_path, verdicts):
        self.tmp_path = tmp_path
        self.verdicts = verdicts
        self.counter_file = tmp_path / "call_counter"
        self.counter_file.write_text("0")
        self.responses_file = tmp_path / "responses.txt"
        self.responses_file.write_text("\n".join(verdicts))
        # Build a shell script that round-robins responses
        self.script = tmp_path / "cycling_claude.sh"
        self.script.write_text(f"""#!/bin/bash
COUNTER_FILE="{self.counter_file}"
RESPONSES_FILE="{self.responses_file}"
N=$(cat "$COUNTER_FILE")
# Read Nth line of responses (0-indexed)
LINE_NUM=$((N + 1))
RESPONSE=$(sed -n "${{LINE_NUM}}p" "$RESPONSES_FILE")
echo $((N + 1)) > "$COUNTER_FILE"
printf '%s' "$RESPONSE"
""")
        import stat as _stat
        self.script.chmod(self.script.stat().st_mode | _stat.S_IXUSR | _stat.S_IXGRP | _stat.S_IXOTH)

    def apply(self, monkeypatch):
        monkeypatch.setenv("HERMES_CLAUDE_CMD", str(self.script))


def test_judge_pair_consistent_mutant_wins(tmp_path, monkeypatch):
    mocker = _JudgeMocker(tmp_path, [
        '{"winner": "B", "reason": "mutant better"}',   # forward: B=mutant wins
        '{"winner": "A", "reason": "mutant better"}',   # swapped: A=mutant wins
    ])
    mocker.apply(monkeypatch)
    b = Budget(max_tokens=100000, max_seconds=60, max_calls=100)
    v = judge_pair("task", "orig response", "mutant response", budget=b)
    assert v.mutant_win_share == 1.0
    assert not v.flipped
    assert not v.parse_failure


def test_judge_pair_flipped_detection(tmp_path, monkeypatch):
    # Judge says "A" both times — means it reversed under swap
    mocker = _JudgeMocker(tmp_path, [
        '{"winner": "A", "reason": "first looks better"}',
        '{"winner": "A", "reason": "first looks better"}',
    ])
    mocker.apply(monkeypatch)
    b = Budget(max_tokens=100000, max_seconds=60, max_calls=100)
    v = judge_pair("task", "orig", "mut", budget=b)
    assert v.flipped
    assert v.mutant_win_share == 0.5


def test_judge_pair_parse_failure(tmp_path, monkeypatch):
    mocker = _JudgeMocker(tmp_path, [
        "I refuse to decide",
        "I refuse to decide",
    ])
    mocker.apply(monkeypatch)
    b = Budget(max_tokens=100000, max_seconds=60, max_calls=100)
    v = judge_pair("task", "orig", "mut", budget=b)
    assert v.parse_failure
    assert v.mutant_win_share == 0.5


# ---------------------------------------------------------------------------
# evaluate() end-to-end with canned responses
# ---------------------------------------------------------------------------

def test_evaluate_insufficient_corpus(tmp_path, monkeypatch):
    orig = _load(tmp_path, BASE_SKILL, "o.md")
    mut = _load(tmp_path, MUTANT_SKILL, "m.md")
    b = Budget(max_tokens=100000, max_seconds=60, max_calls=100)
    res = evaluate(orig, mut, traces=[Trace("hi task", True, [], "base-skill")], budget=b)
    assert res.status == "insufficient_corpus"
    # conciseness/latency still computed
    assert "conciseness" in res.axes
    assert "latency_proxy" in res.axes
    # judge axes are 0.5 ties
    assert res.axes["task_success_rate"] == 0.5


def test_evaluate_computes_conciseness_and_latency(tmp_path, monkeypatch):
    orig = _load(tmp_path, BASE_SKILL, "o.md")
    mut = _load(tmp_path, MUTANT_SKILL, "m.md")
    b = Budget(max_tokens=100000, max_seconds=60, max_calls=100)
    traces = [Trace("a task longer than twenty characters", True)]  # 1 trace — insufficient
    res = evaluate(orig, mut, traces=traces, budget=b)
    # MUTANT is longer, so conciseness < 1
    assert res.axes["conciseness"] < 1.0
    # Same with latency
    assert res.axes["latency_proxy"] > 0.0


def test_evaluate_happy_path_mutant_wins(tmp_path, monkeypatch):
    orig = _load(tmp_path, BASE_SKILL, "o.md")
    mut = _load(tmp_path, MUTANT_SKILL, "m.md")
    # Need: simulate(orig), simulate(mut), judge_forward, judge_swapped
    # for each of 3 traces = 12 calls; alternate simulate responses then judge verdicts
    verdicts = []
    for i in range(3):
        verdicts.append("original did the task")  # simulate original
        verdicts.append("mutant did the task and verified")  # simulate mutant
        verdicts.append('{"winner": "B", "reason": "mutant more thorough"}')  # forward → mutant wins
        verdicts.append('{"winner": "A", "reason": "mutant more thorough"}')  # swapped → mutant wins
    mocker = _JudgeMocker(tmp_path, verdicts)
    mocker.apply(monkeypatch)

    b = Budget(max_tokens=1_000_000, max_seconds=120, max_calls=200)
    traces = [
        Trace("help me refactor this python function please", True),
        Trace("add proper error handling to this module thanks", True),
        Trace("write tests for this class please thank you", True),
    ]
    res = evaluate(orig, mut, traces=traces, budget=b)
    assert res.status == "ok"
    assert res.axes["task_success_rate"] == 1.0
    assert res.pair_count == 6  # 3 general + 3 edge-fallback-to-general
    assert not res.judge_unreliable


def test_evaluate_unreliable_judge_flagged(tmp_path, monkeypatch):
    orig = _load(tmp_path, BASE_SKILL, "o.md")
    mut = _load(tmp_path, MUTANT_SKILL, "m.md")
    # Always flip — judge says "A" both times every pair
    verdicts = []
    for i in range(3):
        verdicts.append("orig sim")
        verdicts.append("mut sim")
        verdicts.append('{"winner": "A", "reason": "first"}')
        verdicts.append('{"winner": "A", "reason": "first"}')
    mocker = _JudgeMocker(tmp_path, verdicts)
    mocker.apply(monkeypatch)

    b = Budget(max_tokens=1_000_000, max_seconds=120, max_calls=200)
    traces = [
        Trace("task one that is long enough please", True),
        Trace("task two that is long enough please", True),
        Trace("task three that is long enough please", True),
    ]
    res = evaluate(orig, mut, traces=traces, budget=b)
    assert res.judge_unreliable
    assert res.pair_flip_count >= 3


def test_evaluate_simulation_failure_counts_as_tie(tmp_path, monkeypatch):
    orig = _load(tmp_path, BASE_SKILL, "o.md")
    mut = _load(tmp_path, MUTANT_SKILL, "m.md")
    # Empty simulate → returns None → counted as tie, no judge call happens
    verdicts = ["", "", "", "", "", "", "", "", ""]
    mocker = _JudgeMocker(tmp_path, verdicts)
    mocker.apply(monkeypatch)

    b = Budget(max_tokens=1_000_000, max_seconds=120, max_calls=200)
    traces = [
        Trace("task one that is long enough please", True),
        Trace("task two that is long enough please", True),
        Trace("task three that is long enough please", True),
    ]
    res = evaluate(orig, mut, traces=traces, budget=b)
    assert res.axes["task_success_rate"] == 0.5  # all ties
