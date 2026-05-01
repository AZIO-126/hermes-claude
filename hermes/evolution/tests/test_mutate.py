"""Tests for mutation operators with HERMES_CLAUDE_CMD mocked to a fake shell."""

import os
import stat
from pathlib import Path

import pytest

from hermes.evolution.budget import Budget
from hermes.evolution.candidates import Candidate, load_candidate, parse_frontmatter
from hermes.evolution.mutate import (
    OPERATORS,
    build_prompt,
    mutate,
    _extract_candidate_file,
    _enforce_frontmatter_preservation,
)


FIXTURE_DIR = Path(__file__).parent / "fixtures"
FAKE_CLAUDE = FIXTURE_DIR / "fake_claude.sh"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

BASE_SKILL = """---
name: base-skill
description: Sample skill for testing
---

# Base Skill

Do step 1.
Do step 2.
"""

PEER_SKILL = """---
name: peer-skill
description: A peer skill
---

# Peer Skill

Pattern Y: always verify before acting.
"""


def _write_skill(tmp_path, text, name="skill.md") -> Candidate:
    p = tmp_path / name
    p.write_text(text)
    return load_candidate(p)


def _set_fake_response(monkeypatch, text):
    monkeypatch.setenv("HERMES_CLAUDE_CMD", str(FAKE_CLAUDE))
    monkeypatch.setenv("FAKE_CLAUDE_RESPONSE", text)
    monkeypatch.delenv("FAKE_CLAUDE_RESPONSE_FILE", raising=False)
    monkeypatch.delenv("FAKE_CLAUDE_EXIT_CODE", raising=False)
    monkeypatch.delenv("FAKE_CLAUDE_SLEEP", raising=False)


# ---------------------------------------------------------------------------
# Ensure fixture is executable (pre-flight)
# ---------------------------------------------------------------------------

def test_fake_claude_script_is_executable():
    assert FAKE_CLAUDE.exists()
    mode = FAKE_CLAUDE.stat().st_mode
    assert mode & stat.S_IXUSR, "fake_claude.sh must be executable (chmod +x)"


# ---------------------------------------------------------------------------
# build_prompt
# ---------------------------------------------------------------------------

def test_build_prompt_edit_contains_raw(tmp_path):
    c = _write_skill(tmp_path, BASE_SKILL)
    p = build_prompt("edit", c)
    assert "base-skill" in p
    assert "Do step 1" in p


def test_build_prompt_combine_requires_peer(tmp_path):
    c = _write_skill(tmp_path, BASE_SKILL)
    with pytest.raises(ValueError):
        build_prompt("combine", c, peer=None)


def test_build_prompt_unknown_operator(tmp_path):
    c = _write_skill(tmp_path, BASE_SKILL)
    with pytest.raises(ValueError):
        build_prompt("nonsense", c)


def test_build_prompt_combine_with_peer(tmp_path):
    c = _write_skill(tmp_path, BASE_SKILL, "a.md")
    peer = _write_skill(tmp_path, PEER_SKILL, "b.md")
    p = build_prompt("combine", c, peer=peer)
    assert "Pattern Y" in p
    assert "Do step 1" in p


# ---------------------------------------------------------------------------
# _extract_candidate_file
# ---------------------------------------------------------------------------

def test_extract_candidate_passes_through_clean_response():
    text = "---\nname: x\ndescription: y\n---\n\nbody"
    assert _extract_candidate_file(text) == text


def test_extract_candidate_strips_prose_prefix():
    text = "Here is the updated skill:\n\n---\nname: x\ndescription: y\n---\n\nbody\n"
    out = _extract_candidate_file(text)
    assert out is not None
    assert out.startswith("---")


def test_extract_candidate_returns_none_when_no_frontmatter():
    assert _extract_candidate_file("just prose, no delimiters") is None


# ---------------------------------------------------------------------------
# _enforce_frontmatter_preservation
# ---------------------------------------------------------------------------

def test_frontmatter_preserved_when_match(tmp_path):
    c = _write_skill(tmp_path, BASE_SKILL)
    clean_mutant = BASE_SKILL.replace("Do step 1.", "Do step 1 carefully.")
    out = _enforce_frontmatter_preservation(c, clean_mutant)
    assert out == clean_mutant


def test_frontmatter_restored_when_mutant_changed_name(tmp_path):
    c = _write_skill(tmp_path, BASE_SKILL)
    bad = BASE_SKILL.replace("name: base-skill", "name: renamed-skill")
    out = _enforce_frontmatter_preservation(c, bad)
    assert out is not None
    # Re-parse and check frontmatter name is back to original
    _, fm, _ = parse_frontmatter(out)
    assert fm["name"] == "base-skill"


def test_frontmatter_returns_none_when_unparseable(tmp_path):
    c = _write_skill(tmp_path, BASE_SKILL)
    assert _enforce_frontmatter_preservation(c, "garbage no delimiters") is None


# ---------------------------------------------------------------------------
# mutate() — each operator under mocked subprocess
# ---------------------------------------------------------------------------

EDITED_BODY = """---
name: base-skill
description: Sample skill for testing
---

# Base Skill

Do step 1 carefully.
Do step 2 and verify.
"""


def test_mutate_edit_returns_candidate(tmp_path, monkeypatch):
    c = _write_skill(tmp_path, BASE_SKILL)
    _set_fake_response(monkeypatch, EDITED_BODY)
    b = Budget(max_tokens=100000, max_seconds=120, max_calls=100)
    out = mutate(c, "edit", budget=b)
    assert out is not None
    assert out.name == "base-skill"
    assert "carefully" in out.body


def test_mutate_name_change_is_repaired(tmp_path, monkeypatch):
    """If Claude tries to rename the skill, we rebuild frontmatter."""
    c = _write_skill(tmp_path, BASE_SKILL)
    naughty = BASE_SKILL.replace("name: base-skill", "name: renamed-skill")
    naughty = naughty.replace("Do step 1.", "Do step 1 differently.")
    _set_fake_response(monkeypatch, naughty)
    b = Budget(max_tokens=100000, max_seconds=120, max_calls=100)
    out = mutate(c, "edit", budget=b)
    assert out is not None
    assert out.name == "base-skill"  # preserved
    assert "differently" in out.body  # body change still applied


def test_mutate_noop_returns_none(tmp_path, monkeypatch):
    c = _write_skill(tmp_path, BASE_SKILL)
    _set_fake_response(monkeypatch, BASE_SKILL)  # identical
    b = Budget(max_tokens=100000, max_seconds=120, max_calls=100)
    assert mutate(c, "edit", budget=b) is None


def test_mutate_empty_response_returns_none(tmp_path, monkeypatch):
    c = _write_skill(tmp_path, BASE_SKILL)
    _set_fake_response(monkeypatch, "")
    b = Budget(max_tokens=100000, max_seconds=120, max_calls=100)
    assert mutate(c, "edit", budget=b) is None


def test_mutate_nonzero_exit_returns_none(tmp_path, monkeypatch):
    c = _write_skill(tmp_path, BASE_SKILL)
    monkeypatch.setenv("HERMES_CLAUDE_CMD", str(FAKE_CLAUDE))
    monkeypatch.setenv("FAKE_CLAUDE_EXIT_CODE", "1")
    monkeypatch.delenv("FAKE_CLAUDE_RESPONSE", raising=False)
    b = Budget(max_tokens=100000, max_seconds=120, max_calls=100)
    assert mutate(c, "edit", budget=b) is None


def test_mutate_timeout_returns_none(tmp_path, monkeypatch):
    c = _write_skill(tmp_path, BASE_SKILL)
    monkeypatch.setenv("HERMES_CLAUDE_CMD", str(FAKE_CLAUDE))
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "3")
    monkeypatch.setenv("FAKE_CLAUDE_RESPONSE", EDITED_BODY)
    b = Budget(max_tokens=100000, max_seconds=120, max_calls=100)
    assert mutate(c, "edit", budget=b, timeout=0.5) is None


def test_mutate_over_budget_returns_none(tmp_path, monkeypatch):
    c = _write_skill(tmp_path, BASE_SKILL)
    _set_fake_response(monkeypatch, EDITED_BODY)
    b = Budget(max_tokens=1, max_seconds=120, max_calls=100)
    # Charge once to push over budget so the check() at top of mutate fails
    b.charge(prompt_len=1000, response_len=1000, seconds=0.1)
    assert mutate(c, "edit", budget=b) is None


def test_mutate_combine_requires_peer(tmp_path, monkeypatch):
    c = _write_skill(tmp_path, BASE_SKILL)
    _set_fake_response(monkeypatch, EDITED_BODY)
    b = Budget(max_tokens=100000, max_seconds=120, max_calls=100)
    # No peer → mutate returns None silently (build_prompt raises, caught)
    assert mutate(c, "combine", peer=None, budget=b) is None


def test_mutate_combine_with_peer_works(tmp_path, monkeypatch):
    c = _write_skill(tmp_path, BASE_SKILL, "a.md")
    peer = _write_skill(tmp_path, PEER_SKILL, "b.md")
    _set_fake_response(monkeypatch, EDITED_BODY)
    b = Budget(max_tokens=100000, max_seconds=120, max_calls=100)
    out = mutate(c, "combine", peer=peer, budget=b)
    assert out is not None


def test_mutate_bad_frontmatter_response_returns_none(tmp_path, monkeypatch):
    c = _write_skill(tmp_path, BASE_SKILL)
    _set_fake_response(monkeypatch, "I cannot do that, sorry.")
    b = Budget(max_tokens=100000, max_seconds=120, max_calls=100)
    assert mutate(c, "edit", budget=b) is None


def test_mutate_growth_ceiling_enforced(tmp_path, monkeypatch):
    c = _write_skill(tmp_path, BASE_SKILL)
    # Massive mutation — 5× original size
    bloated = BASE_SKILL + ("\nextra bloat line." * 200)
    _set_fake_response(monkeypatch, bloated)
    b = Budget(max_tokens=100000, max_seconds=120, max_calls=100)
    out = mutate(c, "edit", budget=b, max_growth=0.25)
    assert out is None


def test_mutate_all_operators_have_templates():
    # Safety net: OPERATORS matches template keys
    from hermes.evolution.mutate import _PROMPT_TEMPLATES
    assert set(OPERATORS) == set(_PROMPT_TEMPLATES.keys())


def test_mutate_missing_description_is_restored_from_original(tmp_path, monkeypatch):
    """If Claude returns frontmatter missing `description`, the preservation
    guard rebuilds from the original. Body changes are still applied."""
    c = _write_skill(tmp_path, BASE_SKILL)
    bad = "---\nname: base-skill\n---\n\nbody text after mutation\n"
    _set_fake_response(monkeypatch, bad)
    b = Budget(max_tokens=100000, max_seconds=120, max_calls=100)
    out = mutate(c, "edit", budget=b)
    assert out is not None
    assert out.description == "Sample skill for testing"
    assert "body text after mutation" in out.body


def test_mutate_unparseable_response_returns_none(tmp_path, monkeypatch):
    c = _write_skill(tmp_path, BASE_SKILL)
    # No frontmatter delimiters at all
    _set_fake_response(monkeypatch, "I refuse. Also here is body text.")
    b = Budget(max_tokens=100000, max_seconds=120, max_calls=100)
    assert mutate(c, "edit", budget=b) is None
