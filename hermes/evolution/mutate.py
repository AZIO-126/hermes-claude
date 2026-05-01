"""Mutation operators for skill evolution.

Each operator is a single `claude --print` call with a specific prompt
template. We never invoke the real Anthropic API — everything goes through
claude_cli.run_claude() which in tests is redirected via HERMES_CLAUDE_CMD.

Operators (see SPEC.md §3.2):
    edit      — preserve semantics, improve clarity
    expand    — add one missing step or caveat (≤ +20% growth)
    compress  — shorten 70-85% of original length
    combine   — merge one useful pattern from a peer skill
    ablate    — remove the weakest/most redundant section

Each operator returns a new Candidate (reassembled with ORIGINAL frontmatter,
never mutated name/description) or None if mutation failed / was discarded
for constraint reasons.

Reference: Hermes' GEPA uses DSPy's reflective proposer
(hermes-gepa/evolution/skills/evolve_skill.py:156-177) which drives mutation
via a single meta-optimizer. We instead enumerate named operators because
we don't have DSPy and want the rationale text to tell the user which
pattern produced each proposal.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Optional

from hermes.evolution.budget import Budget, BudgetExceeded
from hermes.evolution.candidates import (
    Candidate,
    parse_frontmatter,
    reassemble,
    validate_structure,
)
from hermes.evolution.claude_cli import run_claude


OPERATORS = ("edit", "expand", "compress", "combine", "ablate")


_PROMPT_TEMPLATES = {
    "edit": (
        "You are editing an agent skill file (Markdown with YAML frontmatter).\n"
        "Rewrite the BODY ONLY — keep the frontmatter (---...---) exactly as given.\n"
        "Do not change the `name:` or `description:` fields. Do not add new metadata.\n"
        "Improve clarity and concreteness; preserve every decision the skill currently makes.\n"
        "Return the complete file (frontmatter + rewritten body). No commentary.\n\n"
        "=== ORIGINAL SKILL ===\n{raw}\n=== END ORIGINAL ==="
    ),
    "expand": (
        "You are editing an agent skill file (Markdown with YAML frontmatter).\n"
        "Add AT MOST ONE step or caveat that the current text glosses over.\n"
        "Do not touch the frontmatter. Do not invent capabilities the agent does not have.\n"
        "Total file size must grow by no more than 20%.\n"
        "Return the complete file. No commentary.\n\n"
        "=== ORIGINAL SKILL ===\n{raw}\n=== END ORIGINAL ==="
    ),
    "compress": (
        "You are editing an agent skill file (Markdown with YAML frontmatter).\n"
        "Produce a SHORTER variant of the body (target 70-85% of original length).\n"
        "Preserve every decision and tool call the skill currently makes.\n"
        "Do not touch the frontmatter.\n"
        "Return the complete file. No commentary.\n\n"
        "=== ORIGINAL SKILL ===\n{raw}\n=== END ORIGINAL ==="
    ),
    "combine": (
        "You have two agent skill files, X and Y. Both share a category.\n"
        "Produce a variant of X that inherits ONE useful pattern from Y.\n"
        "The result must still read as X (same frontmatter; same `name:`; same `description:`).\n"
        "Do not change X's frontmatter.\n"
        "Return the complete X file, modified. No commentary.\n\n"
        "=== SKILL X (target) ===\n{raw}\n=== END X ===\n\n"
        "=== SKILL Y (peer) ===\n{peer_raw}\n=== END Y ==="
    ),
    "ablate": (
        "You are editing an agent skill file (Markdown with YAML frontmatter).\n"
        "Identify the SINGLE weakest or most redundant section and REMOVE it.\n"
        "Keep everything else unchanged. Do not touch the frontmatter.\n"
        "Return the complete file. No commentary.\n\n"
        "=== ORIGINAL SKILL ===\n{raw}\n=== END ORIGINAL ==="
    ),
}


def build_prompt(
    operator: str,
    cand: Candidate,
    *,
    peer: Optional[Candidate] = None,
) -> str:
    """Render the prompt for a given operator. Raises ValueError for bad
    operator or missing peer when operator is 'combine'."""
    if operator not in _PROMPT_TEMPLATES:
        raise ValueError(f"unknown operator: {operator}")
    tpl = _PROMPT_TEMPLATES[operator]
    if operator == "combine":
        if peer is None:
            raise ValueError("'combine' requires peer=Candidate")
        return tpl.format(raw=cand.raw, peer_raw=peer.raw)
    return tpl.format(raw=cand.raw)


def _extract_candidate_file(response: str) -> Optional[str]:
    """Claude sometimes wraps the response in prose. Try to extract the
    `---...---\\n...` block. Returns the extracted file text or None if
    nothing resembling a frontmatter block is found.

    Strategy:
    1. If response starts with `---`, trust it directly.
    2. Else, find the first `---` line and trim everything before it.
    """
    text = response.strip()
    if text.startswith("---"):
        return text

    # Find first line that is exactly `---` (possibly with surrounding whitespace)
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if line.strip() == "---":
            rest = "\n".join(lines[i:])
            if rest.count("\n---") >= 1:  # needs closing delimiter too
                return rest
    return None


def _enforce_frontmatter_preservation(
    original: Candidate,
    mutant_text: str,
) -> Optional[str]:
    """Ensure name/description are byte-preserved.

    If the mutation changed either field, rebuild the file using the original
    frontmatter_raw. If the body cannot be parsed, return None.
    """
    try:
        fm_raw, fm, body = parse_frontmatter(mutant_text)
    except Exception:
        return None

    mutant_name = str(fm.get("name", "")).strip()
    mutant_desc = str(fm.get("description", "")).strip()

    if mutant_name == original.name and mutant_desc == original.description:
        return mutant_text

    # Frontmatter drifted — rebuild using the original frontmatter.
    return reassemble(original.frontmatter_raw, body)


def _body_growth_ok(original: Candidate, mutant_raw: str, *, max_growth: float = 0.25) -> bool:
    """Reject mutants that grew too much (absolute bytes). 25% ceiling mirrors
    Hermes' `max_prompt_growth = 0.2` with slight slack for formatting.
    """
    if len(original.raw) == 0:
        return True
    return (len(mutant_raw) - len(original.raw)) / len(original.raw) <= max_growth


def mutate(
    cand: Candidate,
    operator: str,
    *,
    peer: Optional[Candidate] = None,
    budget: Budget,
    timeout: float = 60.0,
    max_growth: float = 0.25,
) -> Optional[Candidate]:
    """Run a mutation operator. Returns None on any failure (structural,
    budget, timeout, refusal).

    Never raises — callers iterate operators and try the next one.
    """
    try:
        budget.check()
    except BudgetExceeded:
        return None

    try:
        prompt = build_prompt(operator, cand, peer=peer)
    except ValueError:
        return None

    call = run_claude(prompt, timeout=timeout)
    budget.charge(
        prompt_len=len(prompt),
        response_len=len(call.stdout),
        seconds=call.wall_seconds,
        op=f"mutate:{operator}",
        skill=cand.name,
    )

    if call.timed_out or call.exit_code != 0 or not call.stdout.strip():
        return None

    extracted = _extract_candidate_file(call.stdout)
    if extracted is None:
        return None

    normalized = _enforce_frontmatter_preservation(cand, extracted)
    if normalized is None:
        return None

    if not _body_growth_ok(cand, normalized, max_growth=max_growth):
        # Only apply growth limit for expand/edit; compress/ablate should never hit it
        # but the guard is safe across all operators.
        return None

    problems = validate_structure(normalized)
    if problems:
        return None

    try:
        fm_raw, fm, body = parse_frontmatter(normalized)
    except Exception:
        return None

    if body.strip() == cand.body.strip():
        # No-op mutation: judge would always tie. Treat as failure.
        return None

    return Candidate(
        path=cand.path,
        raw=normalized,
        frontmatter_raw=cand.frontmatter_raw,  # preserved
        frontmatter=cand.frontmatter,  # preserved
        body=body,
        name=cand.name,
        description=cand.description,
        kind=cand.kind,
    )
