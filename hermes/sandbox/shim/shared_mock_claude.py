"""Deterministic mock of ``claude --print``.

Zero-$ stand-in: reads a prompt on stdin and writes a deterministic response
on stdout. Both our implementation (via the ``HERMES_CLAUDE_CMD`` env var) and
the Hermes-faithful reimplementations in this sandbox route their LLM calls
through this module, so the comparison isolates *algorithm* from *LLM*.

Response strategy:
    1. Classify the prompt by keyword regex into one of a small set of tasks
       (skill-synthesis, skill-mutation, judge, compaction-summary, generic).
    2. Emit a template-filled deterministic response for that task.
    3. All randomness is seeded from ``sha256(prompt)`` so replays are identical.

No network. No API keys. A guard at module load asserts no ``anthropic``/
``openai`` SDK gets imported, so even a misconfigured test can't leak.

Install as a subprocess via::

    HERMES_CLAUDE_CMD="python3 .../shared_mock_claude.py"

and the standard ``stdin -> stdout`` contract is preserved.

The hermes modules (memory/compact.py, trace/synth.py, evolution/mutate.py,
evolution/eval.py) all parse raw stdout — NOT a JSON envelope — so this mock
emits plain text (or bare JSON where the caller explicitly wants JSON, e.g.
the judge rubric).
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import sys
from typing import Callable, List, Tuple


# ---------------------------------------------------------------------------
# Safety: refuse to load if the real SDKs got in.
# ---------------------------------------------------------------------------
_BANNED = ("anthropic", "openai")
for _mod in _BANNED:
    if _mod in sys.modules:
        sys.stderr.write(
            f"[shared_mock_claude] REFUSING TO RUN: real SDK '{_mod}' is loaded. "
            "The mock is for zero-$ benchmarking only.\n"
        )
        sys.exit(2)


# ---------------------------------------------------------------------------
# Deterministic RNG keyed by prompt
# ---------------------------------------------------------------------------
def _rng_for(prompt: str) -> random.Random:
    h = hashlib.sha256(prompt.encode("utf-8", errors="replace")).hexdigest()
    return random.Random(int(h[:16], 16))


# ---------------------------------------------------------------------------
# Classifier
# ---------------------------------------------------------------------------
_CLASSIFIERS: List[Tuple[str, str]] = [
    ("judge", r"(?i)(judge|rate|score).*(1-?5|1\s*to\s*5|on four axes|rubric)"),
    ("mutate", r"(?i)(mutate|variant|mutation|evolve)"),
    ("skill_synth", r"(?i)(draft.*skill|skill.*frontmatter|reusable skill|skill review)"),
    ("compact", r"(?i)(compact|summari[sz]e).*(memory|memories|notes)"),
    ("extract", r"(?i)(extract|identify).*(fact|preference|episodic)"),
]


def classify(prompt: str) -> str:
    for label, pattern in _CLASSIFIERS:
        if re.search(pattern, prompt):
            return label
    return "generic"


# ---------------------------------------------------------------------------
# Heuristic extraction
# ---------------------------------------------------------------------------
_TOOL_RE = re.compile(r"\b(Read|Write|Edit|Bash|Grep|Glob|WebFetch)\b")
_NAME_RE = re.compile(r"(?i)name\s*[:=]\s*([A-Za-z0-9_\-]+)")


def _tools_in(prompt: str) -> List[str]:
    seen: List[str] = []
    for m in _TOOL_RE.findall(prompt):
        if m not in seen:
            seen.append(m)
    return seen


# ---------------------------------------------------------------------------
# Response templates
# ---------------------------------------------------------------------------
def _render_skill_synth(prompt: str) -> str:
    tools = _tools_in(prompt) or ["Bash"]
    name_match = _NAME_RE.search(prompt)
    name = name_match.group(1) if name_match else "auto-skill"
    lead = tools[0]
    trail = tools[-1] if len(tools) > 1 else tools[0]
    return (
        f"# {name}\n\n"
        f"Reusable workflow detected across {len(tools)} distinct tool(s): "
        f"{', '.join(tools)}.\n\n"
        "## When to use\n\n"
        f"Apply when the user asks for a task that starts with `{lead}` "
        f"and finishes with `{trail}`. Typical cues: repeated invocations "
        "of the same tool set in one session.\n\n"
        "## Procedure\n\n"
        + "\n".join(f"{i+1}. Call `{t}` with the minimal arguments." for i, t in enumerate(tools))
        + "\n\n## Notes\n\n"
        "- Prefer idempotent commands.\n"
        "- If any step fails, re-run the last successful step.\n"
    )


def _render_mutation(prompt: str) -> str:
    rng = _rng_for(prompt)
    variant_id = rng.randint(1, 999)
    fm_match = re.search(r"^---\n([\s\S]*?)\n---", prompt, re.MULTILINE)
    if fm_match:
        fm = fm_match.group(0)
    else:
        fm = (
            "---\n"
            f"name: mutant-{variant_id}\n"
            f"description: Mutant variant of the seed skill.\n"
            "version: 0.1.0-mutant\n"
            "platforms: [macos, linux]\n"
            "---"
        )
    styles = [
        "Condensed: keep only the load-bearing step, strip preamble.",
        "Expanded: add explicit preconditions + rollback step.",
        "Reframed: recast as a checklist rather than prose.",
    ]
    pick = rng.choice(styles)
    body = (
        f"## Mutation strategy\n\n{pick}\n\n"
        "## Procedure\n\n"
        "1. Verify the workspace is clean.\n"
        "2. Execute the primary tool call.\n"
        "3. Confirm the result matches the expected invariant.\n"
        "4. If confirmation fails, emit `[RETRY]` and stop.\n\n"
        "## Notes\n\n"
        f"- Variant seed: {variant_id}\n"
        "- Preserves frontmatter contract.\n"
    )
    return f"{fm}\n\n{body}"


def _render_judge(prompt: str) -> str:
    rng = _rng_for(prompt)
    m = re.search(r"BEGIN_CANDIDATE\n([\s\S]*?)\nEND_CANDIDATE", prompt)
    cand = m.group(1) if m else prompt

    def _clamp(x: float) -> int:
        return max(1, min(5, int(round(x))))

    tools_in_prompt = set(_tools_in(prompt))
    tools_in_cand = set(_tools_in(cand))
    overlap = len(tools_in_prompt & tools_in_cand)
    base = 2.5 + rng.uniform(-0.3, 0.3)
    correctness = _clamp(base + 0.6 * overlap)

    specificity = len(re.findall(r"/[^ \n]{10,}", cand))
    gen = _clamp(3.0 + rng.uniform(-0.3, 0.3) - 0.3 * specificity)

    has_fm = "---" in cand and "name:" in cand
    has_hdr = bool(re.search(r"^##?\s", cand, re.MULTILINE))
    fmt = _clamp(
        2.0 + (1.5 if has_fm else 0.0) + (1.0 if has_hdr else 0.0) + rng.uniform(-0.3, 0.3)
    )

    n = len(cand)
    if 400 <= n <= 2500:
        length_score = 5
    elif 200 <= n < 400 or 2500 < n <= 4000:
        length_score = 4
    elif 100 <= n < 200 or 4000 < n <= 6000:
        length_score = 3
    elif n < 100 or n > 8000:
        length_score = 1
    else:
        length_score = 2
    length_score = _clamp(length_score + rng.uniform(-0.3, 0.3))

    return json.dumps({
        "correctness": correctness,
        "generalizability": gen,
        "format_compliance": fmt,
        "length_discipline": length_score,
        "notes": "deterministic mock judge",
    })


def _render_compact(prompt: str) -> str:
    rng = _rng_for(prompt)
    bullets = re.findall(r"(?m)^[-*]\s+(.+)$", prompt)
    if not bullets:
        return "Summary: no bullet points detected; no compaction possible."
    picks = sorted(bullets, key=lambda b: abs(len(b) - 60))[:3]
    return (
        "Compacted summary:\n"
        + "\n".join(f"- {b}" for b in picks)
        + f"\n\n(n_source={len(bullets)}, seed={rng.randint(1000,9999)})"
    )


def _render_extract(prompt: str) -> str:
    return json.dumps({
        "facts": ["User is running a benchmark"],
        "preferences": [],
        "episodic": [],
    })


def _render_generic(prompt: str) -> str:
    rng = _rng_for(prompt)
    return (
        "[MOCK] Deterministic response. Prompt hash prefix: "
        f"{hashlib.sha256(prompt.encode()).hexdigest()[:12]}; "
        f"nonce={rng.randint(0, 99999)}."
    )


_DISPATCH: dict[str, Callable[[str], str]] = {
    "skill_synth": _render_skill_synth,
    "mutate": _render_mutation,
    "judge": _render_judge,
    "compact": _render_compact,
    "extract": _render_extract,
    "generic": _render_generic,
}


def respond(prompt: str) -> str:
    label = classify(prompt)
    return _DISPATCH[label](prompt)


def main() -> int:
    _args = [a for a in sys.argv[1:] if a != "--print"]
    prompt = sys.stdin.read()
    out = respond(prompt)
    sys.stdout.write(out)
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
