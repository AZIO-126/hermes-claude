"""SessionStart bootloader.

Emits a JSON object suitable for Claude Code's SessionStart hook protocol:
a block of "memory context" text for injection into the session, plus a
short advisory about what's in the store and how to access more via the
MCP tools.

Key design constraint (from Hermes ``tools/memory_tool.py:11-13``, 115-140):

> Both files are **read once and injected into system prompt** at session
> init. Never modified mid-session to preserve Anthropic prompt cache.

That means: for any given DB state, THIS BOOTLOADER MUST EMIT BYTE-
IDENTICAL OUTPUT. No "generated at" timestamps, no wall-clock references,
no ordering based on `time.time()` floats. Determinism is a correctness
invariant, not a nicety.

Cite: SPEC.md §Cache-preservation discipline.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from .store import MemoryStore, COMPACTED_KIND, VALID_KINDS, MemoryRow


# Matches Hermes memory budgets: 2200 (MEMORY) + 1375 (USER) ≈ 3575.
DEFAULT_CHAR_BUDGET = 3600


@dataclass
class BootloadPayload:
    context_text: str      # the actual block we inject
    chars_used: int
    items_included: int
    items_dropped: int
    stats: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "context_text": self.context_text,
            "chars_used": self.chars_used,
            "items_included": self.items_included,
            "items_dropped": self.items_dropped,
            "stats": self.stats,
        }

    def to_hook_output(self) -> Dict[str, Any]:
        """Claude Code SessionStart hook output schema.

        Shape per Anthropic docs: a JSON object with ``hookSpecificOutput``
        and ``additionalContext`` string fields. We emit a stable minimal
        shape; the integration step (INTEGRATION_NOTES.md) wires it up.
        """
        return {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": self.context_text,
            },
            "systemMessage": (
                f"Hermes memory loaded: {self.items_included} items "
                f"({self.chars_used}/{DEFAULT_CHAR_BUDGET} chars). "
                f"Use memory_search / memory_recent for more."
            ),
        }


# ---------------------------------------------------------------------------
# Payload composition
# ---------------------------------------------------------------------------
_HEADER = "═" * 46
_KIND_ORDER = [
    "user_profile",
    "preference",
    "fact",
    "project_state",
    "error_resolution",
    "skill_note",
    "episodic",
]


def _render_section(title: str, rows: List[MemoryRow]) -> str:
    if not rows:
        return ""
    lines = [f"{_HEADER}", f"{title}", f"{_HEADER}"]
    # Stable order: by id ASC (NOT by ts — ts is a float and can introduce
    # nondeterminism across restores/backups)
    for r in sorted(rows, key=lambda x: x.id):
        lines.append(f"- {r.content}")
    return "\n".join(lines)


def build_payload(
    store: MemoryStore,
    *,
    char_budget: int = DEFAULT_CHAR_BUDGET,
    top_k_compacted: int = 8,
    top_k_per_kind: int = 5,
) -> BootloadPayload:
    """Compose the frozen context block from current DB state.

    Algorithm:
      1. Include ALL compacted_memory rows (up to ``top_k_compacted``),
         sorted by id ASC for stability.
      2. For each kind (in a fixed priority order), include up to
         ``top_k_per_kind`` most-recent uncompacted raw rows — but sorted
         by id ASC in the output for byte-stability.
      3. If total chars exceed ``char_budget``, drop from LOW-priority
         kinds first (right side of _KIND_ORDER).

    The recency selection at step 2 *does* depend on ts, but that's
    happening in-memory to pick which rows are included; the *output
    rendering* is always id-sorted. So as long as the DB state is the
    same, the output is the same.
    """
    # Compacted rows
    comp_all = store.recent(kind=COMPACTED_KIND, limit=max(top_k_compacted, 1))
    comp_rows = list(comp_all)

    # Raw rows per kind (recency-selected, but rendered stably)
    raw_by_kind: Dict[str, List[MemoryRow]] = {}
    for k in _KIND_ORDER:
        if k not in VALID_KINDS:
            continue
        raw_by_kind[k] = store.recent(kind=k, limit=top_k_per_kind)

    # Compose sections in priority order
    sections: List[tuple[str, List[MemoryRow]]] = []
    if comp_rows:
        sections.append(("COMPACTED MEMORY (long-term summaries)", comp_rows))
    kind_titles = {
        "user_profile": "USER PROFILE",
        "preference": "PREFERENCES",
        "fact": "FACTS",
        "project_state": "PROJECT STATE",
        "error_resolution": "ERROR RESOLUTIONS",
        "skill_note": "SKILL NOTES",
        "episodic": "EPISODIC",
    }
    for k in _KIND_ORDER:
        if raw_by_kind.get(k):
            sections.append((kind_titles[k], raw_by_kind[k]))

    # Budget enforcement: render sections in order, drop from end if over.
    # Budget is applied to the FINAL context_text (including the intro line),
    # not just the section blocks, so the emitted payload is guaranteed
    # <= char_budget.
    INTRO = (
        "The following is persistent memory recalled from prior sessions. "
        "Treat as durable background; the live user message follows.\n\n"
    )
    rendered_parts: List[str] = []
    items_included = 0
    items_dropped = 0

    def _current_total() -> int:
        if not rendered_parts:
            return 0
        return len(INTRO) + sum(len(p) for p in rendered_parts) + 2 * (len(rendered_parts) - 1)

    budget_exhausted = False
    for i, (title, rows) in enumerate(sections):
        if budget_exhausted:
            items_dropped += len(rows)
            continue
        block = _render_section(title, rows)
        if not block:
            continue
        # Try to add; shrink the block (drop rows from the end) until it fits
        trimmed = list(rows)
        block = _render_section(title, trimmed)
        # Compute what total would become if we added this block
        add_overhead = 2 if rendered_parts else len(INTRO)
        while trimmed and _current_total() + len(block) + add_overhead > char_budget:
            trimmed.pop()
            items_dropped += 1
            block = _render_section(title, trimmed)
        if trimmed:
            rendered_parts.append(block)
            items_included += len(trimmed)
            if len(trimmed) < len(rows):
                budget_exhausted = True
        else:
            # Nothing fit — mark budget exhausted so later sections are dropped
            items_dropped += len(rows) - (len(rows) - len(trimmed))
            budget_exhausted = True

    context = INTRO + "\n\n".join(rendered_parts) if rendered_parts else ""

    stats = store.stats().to_dict()
    return BootloadPayload(
        context_text=context,
        chars_used=len(context),
        items_included=items_included,
        items_dropped=items_dropped,
        stats=stats,
    )


def emit_hook_output(store: MemoryStore, *, char_budget: int = DEFAULT_CHAR_BUDGET) -> str:
    """Return a deterministic JSON string suitable for `print(...)` in a hook.

    Uses ``sort_keys=True`` and no whitespace dependence to guarantee that
    identical DB state produces identical bytes.
    """
    payload = build_payload(store, char_budget=char_budget)
    return json.dumps(payload.to_hook_output(), sort_keys=True, ensure_ascii=False)
