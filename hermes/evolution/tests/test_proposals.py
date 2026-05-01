"""Tests for proposal directory contract."""

import json
import pytest
from pathlib import Path

from hermes.evolution.proposals import (
    write_proposal,
    list_proposals,
    apply_proposal,
    _compute_diff,
    _slugify,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

ORIGINAL_SKILL = """---
name: my-skill
description: does a thing
---

Step 1: do stuff.
Step 2: do more stuff.
"""

MUTANT_SKILL = """---
name: my-skill
description: does a thing
---

Step 1: do the thing carefully.
Step 2: do more of it.
Step 3: verify.
"""


# ---------------------------------------------------------------------------
# _slugify
# ---------------------------------------------------------------------------

def test_slugify_basic():
    assert _slugify("my-skill") == "my-skill"


def test_slugify_strips_specials():
    assert _slugify("my skill!!!") == "my-skill"


def test_slugify_empty_fallback():
    assert _slugify("") == "unnamed"


def test_slugify_truncates():
    s = _slugify("a" * 200)
    assert len(s) <= 64


# ---------------------------------------------------------------------------
# _compute_diff
# ---------------------------------------------------------------------------

def test_diff_empty_when_identical():
    assert _compute_diff("abc", "abc", "foo.md") == ""


def test_diff_has_unified_format_markers():
    d = _compute_diff("abc\n", "xyz\n", "foo.md")
    assert d.startswith("---") or "--- a/foo.md" in d
    assert "+xyz" in d
    assert "-abc" in d


# ---------------------------------------------------------------------------
# write_proposal
# ---------------------------------------------------------------------------

def test_write_proposal_creates_all_five_files(tmp_path):
    proposals = tmp_path / "proposals"
    skill_path = tmp_path / "my-skill.md"
    skill_path.write_text(ORIGINAL_SKILL)

    evaluation = {
        "axes": {
            "task_success_rate": 0.7,
            "conciseness": 0.9,
            "robustness": 0.6,
            "latency_proxy": 0.85,
        },
        "judge_unreliable": False,
        "pair_count": 4,
    }

    proposal_dir = write_proposal(
        proposals,
        skill_name="my-skill",
        skill_path=skill_path,
        original_raw=ORIGINAL_SKILL,
        mutant_raw=MUTANT_SKILL,
        evaluation=evaluation,
        operator="expand",
        rationale="Added missing verification step.",
        timestamp="20260417-030000",
    )

    assert proposal_dir.is_dir()
    assert proposal_dir.name == "20260417-030000-my-skill"
    for f in ["ORIGINAL.md", "MUTANT.md", "DIFF.patch", "EVAL.json", "RATIONALE.md"]:
        assert (proposal_dir / f).exists()


def test_write_proposal_eval_json_parses(tmp_path):
    proposals = tmp_path / "proposals"
    skill_path = tmp_path / "my-skill.md"
    skill_path.write_text(ORIGINAL_SKILL)

    proposal_dir = write_proposal(
        proposals,
        skill_name="my-skill",
        skill_path=skill_path,
        original_raw=ORIGINAL_SKILL,
        mutant_raw=MUTANT_SKILL,
        evaluation={"axes": {"task_success_rate": 0.8}, "judge_unreliable": False},
        operator="edit",
        rationale="r",
        timestamp="20260417-030000",
    )
    meta = json.loads((proposal_dir / "EVAL.json").read_text())
    assert meta["operator"] == "edit"
    assert meta["skill_name"] == "my-skill"
    assert meta["skill_path"] == str(skill_path)
    assert meta["axes"]["task_success_rate"] == 0.8


def test_write_proposal_diff_is_nonempty_when_body_changes(tmp_path):
    proposals = tmp_path / "proposals"
    skill_path = tmp_path / "my-skill.md"
    skill_path.write_text(ORIGINAL_SKILL)

    proposal_dir = write_proposal(
        proposals,
        skill_name="my-skill",
        skill_path=skill_path,
        original_raw=ORIGINAL_SKILL,
        mutant_raw=MUTANT_SKILL,
        evaluation={"axes": {}},
        operator="expand",
        rationale="r",
        timestamp="20260417-030000",
    )
    diff = (proposal_dir / "DIFF.patch").read_text()
    assert diff, "Diff should be non-empty"
    assert "Step 3: verify" in diff


def test_write_proposal_diff_empty_when_identical(tmp_path):
    proposals = tmp_path / "proposals"
    skill_path = tmp_path / "my-skill.md"
    skill_path.write_text(ORIGINAL_SKILL)

    proposal_dir = write_proposal(
        proposals,
        skill_name="my-skill",
        skill_path=skill_path,
        original_raw=ORIGINAL_SKILL,
        mutant_raw=ORIGINAL_SKILL,
        evaluation={"axes": {}},
        operator="edit",
        rationale="r",
        timestamp="20260417-030000",
    )
    diff = (proposal_dir / "DIFF.patch").read_text()
    assert diff == ""


def test_write_proposal_cleanup_on_bad_rationale(tmp_path, monkeypatch):
    """If something fails mid-write, no partial dir should leak."""
    proposals = tmp_path / "proposals"
    skill_path = tmp_path / "my-skill.md"
    skill_path.write_text(ORIGINAL_SKILL)

    # Force a failure: pass a bytes value that json.dumps will reject
    class NotSerializable:
        pass

    # Using a non-serializable type inside the eval dict forces JSON to raise
    with pytest.raises(TypeError):
        write_proposal(
            proposals,
            skill_name="my-skill",
            skill_path=skill_path,
            original_raw=ORIGINAL_SKILL,
            mutant_raw=MUTANT_SKILL,
            evaluation={"blob": NotSerializable()},
            operator="edit",
            rationale="r",
            timestamp="20260417-030000",
        )

    # No tmp dir should remain
    tmp_dirs = [p for p in proposals.iterdir() if p.name.startswith(".")]
    assert tmp_dirs == []


# ---------------------------------------------------------------------------
# list_proposals
# ---------------------------------------------------------------------------

def test_list_proposals_empty_when_root_missing(tmp_path):
    assert list_proposals(tmp_path / "nope") == []


def test_list_proposals_returns_newest_first(tmp_path):
    proposals = tmp_path / "proposals"
    skill_path = tmp_path / "x.md"
    skill_path.write_text(ORIGINAL_SKILL)
    for ts in ["20260401-000000", "20260417-000000", "20260410-000000"]:
        write_proposal(
            proposals,
            skill_name="x",
            skill_path=skill_path,
            original_raw=ORIGINAL_SKILL,
            mutant_raw=MUTANT_SKILL,
            evaluation={"axes": {}},
            operator="edit",
            rationale="r",
            timestamp=ts,
        )
    listed = list_proposals(proposals)
    ids = [p["id"] for p in listed]
    assert ids == ["20260417-000000-x", "20260410-000000-x", "20260401-000000-x"]


def test_list_proposals_skips_dot_prefixed_dirs(tmp_path):
    proposals = tmp_path / "proposals"
    proposals.mkdir()
    (proposals / ".tmp-thing").mkdir()
    (proposals / ".tmp-thing" / "junk").write_text("")
    assert list_proposals(proposals) == []


# ---------------------------------------------------------------------------
# apply_proposal
# ---------------------------------------------------------------------------

def test_apply_proposal_requires_yes(tmp_path):
    proposals = tmp_path / "proposals"
    skill_path = tmp_path / "live-skill.md"
    skill_path.write_text(ORIGINAL_SKILL)
    proposal_dir = write_proposal(
        proposals,
        skill_name="live-skill",
        skill_path=skill_path,
        original_raw=ORIGINAL_SKILL,
        mutant_raw=MUTANT_SKILL,
        evaluation={"axes": {}},
        operator="edit",
        rationale="r",
    )
    with pytest.raises(PermissionError):
        apply_proposal(proposal_dir, yes=False)
    # skill file unchanged
    assert skill_path.read_text() == ORIGINAL_SKILL


def test_apply_proposal_with_yes_writes(tmp_path):
    proposals = tmp_path / "proposals"
    skill_path = tmp_path / "live-skill.md"
    skill_path.write_text(ORIGINAL_SKILL)
    proposal_dir = write_proposal(
        proposals,
        skill_name="live-skill",
        skill_path=skill_path,
        original_raw=ORIGINAL_SKILL,
        mutant_raw=MUTANT_SKILL,
        evaluation={"axes": {}},
        operator="edit",
        rationale="r",
    )
    apply_proposal(proposal_dir, yes=True)
    assert skill_path.read_text() == MUTANT_SKILL


def test_apply_proposal_dry_run_does_not_write(tmp_path):
    proposals = tmp_path / "proposals"
    skill_path = tmp_path / "live-skill.md"
    skill_path.write_text(ORIGINAL_SKILL)
    proposal_dir = write_proposal(
        proposals,
        skill_name="live-skill",
        skill_path=skill_path,
        original_raw=ORIGINAL_SKILL,
        mutant_raw=MUTANT_SKILL,
        evaluation={"axes": {}},
        operator="edit",
        rationale="r",
    )
    target = apply_proposal(proposal_dir, dry_run=True)
    assert target == skill_path
    assert skill_path.read_text() == ORIGINAL_SKILL


def test_apply_proposal_missing_mutant_raises(tmp_path):
    proposal_dir = tmp_path / "p"
    proposal_dir.mkdir()
    (proposal_dir / "EVAL.json").write_text("{}")
    with pytest.raises(FileNotFoundError):
        apply_proposal(proposal_dir, yes=True)
