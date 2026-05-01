"""Tests for budget tracking."""

import json
import pytest

from hermes.evolution.budget import Budget, BudgetExceeded


def test_budget_initial_state():
    b = Budget(max_tokens=1000, max_seconds=60, max_calls=10)
    snap = b.snapshot()
    assert snap["tokens_used"] == 0
    assert snap["seconds_used"] == 0.0
    assert snap["calls_made"] == 0
    b.check()  # should not raise


def test_budget_charge_accumulates():
    b = Budget(max_tokens=1000, max_seconds=60, max_calls=10)
    b.charge(prompt_len=100, response_len=100, seconds=1.0)
    assert b.tokens_used == 50  # (100+100)//4
    assert b.seconds_used == 1.0
    assert b.calls_made == 1


def test_budget_multiple_charges_accumulate():
    b = Budget(max_tokens=1000, max_seconds=60, max_calls=10)
    b.charge(prompt_len=400, response_len=400, seconds=2.0)
    b.charge(prompt_len=400, response_len=400, seconds=3.0)
    assert b.tokens_used == 400
    assert b.seconds_used == 5.0
    assert b.calls_made == 2


def test_budget_check_under_cap_no_raise():
    b = Budget(max_tokens=100, max_seconds=60, max_calls=10)
    b.charge(prompt_len=100, response_len=100, seconds=1.0)  # 50 tokens
    b.check()


def test_budget_check_token_cap_hit_raises():
    b = Budget(max_tokens=100, max_seconds=60, max_calls=10)
    b.charge(prompt_len=400, response_len=400, seconds=1.0)  # 200 tokens
    with pytest.raises(BudgetExceeded) as exc:
        b.check()
    assert "token" in exc.value.reason
    assert exc.value.snapshot["tokens_used"] == 200


def test_budget_check_time_cap_hit_raises():
    b = Budget(max_tokens=10000, max_seconds=5, max_calls=100)
    b.charge(prompt_len=0, response_len=0, seconds=10.0)
    with pytest.raises(BudgetExceeded) as exc:
        b.check()
    assert "time" in exc.value.reason


def test_budget_check_call_cap_hit_raises():
    b = Budget(max_tokens=10000, max_seconds=60, max_calls=2)
    b.charge(prompt_len=10, response_len=10, seconds=0.1)
    b.charge(prompt_len=10, response_len=10, seconds=0.1)
    with pytest.raises(BudgetExceeded) as exc:
        b.check()
    assert "call" in exc.value.reason


def test_budget_charge_rejects_negative():
    b = Budget()
    with pytest.raises(ValueError):
        b.charge(prompt_len=-1, response_len=10, seconds=1.0)
    with pytest.raises(ValueError):
        b.charge(prompt_len=10, response_len=-1, seconds=1.0)
    with pytest.raises(ValueError):
        b.charge(prompt_len=10, response_len=10, seconds=-1.0)


def test_budget_soft_exhausted_80_percent():
    b = Budget(max_tokens=100, max_seconds=60, max_calls=10)
    b.charge(prompt_len=200, response_len=200, seconds=1.0)  # 100 tokens, at cap
    assert b.is_soft_exhausted(threshold=0.8)


def test_budget_soft_exhausted_below_threshold():
    b = Budget(max_tokens=100, max_seconds=60, max_calls=10)
    b.charge(prompt_len=100, response_len=100, seconds=1.0)  # 50 tokens = 50%
    assert not b.is_soft_exhausted(threshold=0.8)


def test_budget_remaining_after_charge():
    b = Budget(max_tokens=1000, max_seconds=60, max_calls=10)
    b.charge(prompt_len=400, response_len=400, seconds=5.0)
    rem = b.remaining()
    assert rem["tokens_remaining"] == 1000 - 200
    assert rem["seconds_remaining"] == 55.0
    assert rem["calls_remaining"] == 9


def test_budget_logs_to_path(tmp_path):
    log = tmp_path / "calls.jsonl"
    b = Budget(max_tokens=10000, max_seconds=60, max_calls=10, log_path=log)
    b.charge(prompt_len=100, response_len=100, seconds=0.5, op="mutate", skill="foo")
    b.charge(prompt_len=200, response_len=50, seconds=0.3, op="judge", skill="foo")

    lines = log.read_text().strip().split("\n")
    assert len(lines) == 2
    entries = [json.loads(line) for line in lines]
    assert entries[0]["op"] == "mutate"
    assert entries[0]["skill"] == "foo"
    assert entries[0]["tokens_proxy"] == 50
    assert entries[1]["op"] == "judge"


def test_budget_log_path_none_noop():
    # Should not raise even if log_path is None
    b = Budget(log_path=None)
    b.charge(prompt_len=10, response_len=10, seconds=0.1)


def test_budget_log_write_failure_is_swallowed(tmp_path):
    # Point log at a directory that exists so open() would fail
    bad_path = tmp_path  # directory, not file
    b = Budget(log_path=bad_path)
    # Should not raise
    b.charge(prompt_len=10, response_len=10, seconds=0.1)


def test_budget_exceeded_snapshot_contains_usage():
    b = Budget(max_tokens=10, max_seconds=60, max_calls=100)
    b.charge(prompt_len=100, response_len=100, seconds=1.0)
    try:
        b.check()
    except BudgetExceeded as e:
        assert e.snapshot["tokens_used"] == 50
        assert e.snapshot["max_tokens"] == 10
    else:
        pytest.fail("expected BudgetExceeded")


def test_budget_zero_cap_means_no_cap():
    # max_tokens=0 means "no cap" per docstring — check passes regardless.
    b = Budget(max_tokens=0, max_seconds=60, max_calls=100)
    b.charge(prompt_len=100000, response_len=100000, seconds=1.0)
    b.check()  # should not raise
