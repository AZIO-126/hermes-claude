"""Nudge decision engine — pure, deterministic, testable.

Hermes references:
- ``run_agent.py:1209`` ``_iters_since_skill = 0``
- ``run_agent.py:1331-1334`` ``_skill_nudge_interval = 10``
- ``run_agent.py:7463-7467`` counter reset on ``skill_manage``/``memory``
- ``run_agent.py:11318-11324`` ``_should_review_skills`` at turn end
- ``run_agent.py:2351-2359`` ``_SKILL_REVIEW_PROMPT`` (we reuse it verbatim)

See SPEC.md §5 for rule statements R1–R4.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from .store import NudgeRow, TraceStore, utc_iso_now

# ----- thresholds (env-overridable) ------------------------------------

SKILL_NUDGE_INTERVAL = int(os.environ.get("HERMES_SKILL_NUDGE_INTERVAL", "10"))
TOOL_SEQUENCE_NUDGE_MIN = int(
    os.environ.get("HERMES_TOOL_SEQUENCE_NUDGE_MIN", "5")
)
ERROR_RETRY_CONSECUTIVE = int(
    os.environ.get("HERMES_ERROR_RETRY_CONSECUTIVE", "3")
)
ERROR_SESSION_TOTAL = int(os.environ.get("HERMES_ERROR_SESSION_TOTAL", "5"))

# Hermes review prompt — verbatim copy from run_agent.py:2351-2359.
SKILL_REVIEW_PROMPT = (
    "Review the conversation above and consider saving or updating a "
    "skill if appropriate.\n\n"
    "Focus on: was a non-trivial approach used to complete a task that "
    "required trial and error, or changing course due to experiential "
    "findings along the way, or did the user expect or desire a "
    "different method or outcome?\n\n"
    "If a relevant skill already exists, update it with what you "
    "learned. Otherwise, create a new skill if the approach is "
    "reusable.\n"
    "If nothing is worth saving, just say 'Nothing to save.' and stop."
)

# Tools that count as "skill-like writes" — seeing one of these with a
# path under .claude/skills/ or .claude/commands/ resets the counter.
_SKILL_WRITE_TOOLS = {"Write", "Edit", "MultiEdit"}

# Tools that we consider "workflow-authoring" for the R2 predicate.
_WORKFLOW_WRITE_TOOLS = {"Write", "Edit", "MultiEdit"}


# ---------------------------------------------------------------------
# Data carriers
# ---------------------------------------------------------------------


@dataclass
class NudgeDecision:
    """Result of ``NudgeEngine.decide`` — what the hook should do."""

    fire: bool
    kind: str = ""  # skill_review | tool_sequence | error_pattern | none
    rule: str = ""
    message: str = ""
    payload: Dict[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.payload is None:
            self.payload = {}


# ---------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------


class NudgeEngine:
    """Pure rules over a ``TraceStore``.

    No I/O beyond what the store exposes. Construct with a store
    instance; each public method returns a ``NudgeDecision``.
    """

    def __init__(self, store: TraceStore) -> None:
        self.store = store

    # ------------------------------------------------------------
    # Called from post_tool_use hook — handles counter resets.
    # ------------------------------------------------------------

    def on_post_tool_use(
        self,
        session_id: str,
        tool_name: str,
        tool_input: Dict[str, Any],
    ) -> None:
        """Reset the skill counter when the model actually edits a
        skill/command file (the Claude-Code analogue of Hermes'
        ``skill_manage`` tool — see run_agent.py:7466-7467)."""
        if tool_name not in _SKILL_WRITE_TOOLS:
            return
        path = self._path_of(tool_input)
        if path is None:
            return
        norm = path.replace("\\", "/").lower()
        if (
            ".claude/skills/" in norm
            or ".claude/commands/" in norm
            or norm.endswith("skill.md")
            or "/skills/" in norm
            or "/commands/" in norm
        ):
            self.store.reset_iters_since_skill(session_id)

    @staticmethod
    def _path_of(tool_input: Any) -> Optional[str]:
        if not isinstance(tool_input, dict):
            return None
        for key in ("file_path", "path", "notebook_path"):
            val = tool_input.get(key)
            if isinstance(val, str) and val:
                return val
        return None

    # ------------------------------------------------------------
    # Stop hook entry point — decides what (if any) nudge to fire.
    # ------------------------------------------------------------

    def decide_on_stop(self, session_id: str) -> NudgeDecision:
        sess = self.store.get_session(session_id)
        if sess is None:
            return NudgeDecision(fire=False, kind="none", rule="no-session")

        # --- R1: skill-review (Hermes-faithful) --------------------
        if sess.iters_since_skill >= SKILL_NUDGE_INTERVAL:
            payload = {
                "iters_since_skill": sess.iters_since_skill,
                "threshold": SKILL_NUDGE_INTERVAL,
                "tool_call_count": sess.tool_call_count,
            }
            return NudgeDecision(
                fire=True,
                kind="skill_review",
                rule=f"iters_since_skill>={SKILL_NUDGE_INTERVAL}",
                message=SKILL_REVIEW_PROMPT,
                payload=payload,
            )

        # --- R3: error-retry pattern ------------------------------
        recent = self.store.recent_tool_events(session_id, limit=50)
        err_decision = self._check_error_pattern(recent, sess)
        if err_decision.fire:
            return err_decision

        # --- R2: tool-sequence nudge ------------------------------
        seq_decision = self._check_tool_sequence(recent, sess)
        if seq_decision.fire:
            return seq_decision

        return NudgeDecision(fire=False, kind="none", rule="no-match")

    # ------------------------------------------------------------
    # R2 — tool sequence predicate
    # ------------------------------------------------------------

    def _check_tool_sequence(
        self, recent: List[Tuple[str, bool, str]], sess
    ) -> NudgeDecision:
        """Fire if the most recent turn shows a "workflow-y" sequence.

        ``recent`` is newest-first. We need the contiguous tail that
        represents "this turn"; Claude Code doesn't mark turn
        boundaries on PostToolUse, so we use a proxy: the last N
        events that fall within the current Stop-window. Since Stop
        fires at turn end and we increment ``iters_since_skill`` per
        event, we can bound the window by that counter.
        """
        window = min(len(recent), sess.iters_since_skill, 50)
        if window < TOOL_SEQUENCE_NUDGE_MIN:
            return NudgeDecision(fire=False, kind="none", rule="seq<min")
        tail = recent[:window]
        names = [t[0] for t in tail]
        distinct = set(names)
        if len(distinct) < 3:
            return NudgeDecision(fire=False, kind="none", rule="seq-not-distinct")
        if not any(n in _WORKFLOW_WRITE_TOOLS for n in distinct):
            return NudgeDecision(fire=False, kind="none", rule="seq-no-write")
        # Last non-Read tool must be successful (not is_error).
        last_non_read = next(
            (t for t in tail if t[0] != "Read"),
            None,
        )
        if last_non_read is None or last_non_read[1]:
            return NudgeDecision(fire=False, kind="none", rule="seq-trailing-error")
        payload = {
            "window": window,
            "names_reversed": names,  # newest first, for audit
            "distinct": sorted(distinct),
        }
        return NudgeDecision(
            fire=True,
            kind="tool_sequence",
            rule=f"tool_sequence>={TOOL_SEQUENCE_NUDGE_MIN}",
            message=SKILL_REVIEW_PROMPT,
            payload=payload,
        )

    # ------------------------------------------------------------
    # R3 — error pattern predicate
    # ------------------------------------------------------------

    def _check_error_pattern(
        self, recent: List[Tuple[str, bool, str]], sess
    ) -> NudgeDecision:
        # Consecutive same-tool errors (newest first).
        if recent:
            streak_tool: Optional[str] = None
            streak_len = 0
            for (name, is_err, _ts) in recent:
                if not is_err:
                    break
                if streak_tool is None:
                    streak_tool = name
                    streak_len = 1
                elif name == streak_tool:
                    streak_len += 1
                else:
                    break
            if streak_tool and streak_len >= ERROR_RETRY_CONSECUTIVE:
                payload = {
                    "streak_tool": streak_tool,
                    "streak_len": streak_len,
                    "threshold": ERROR_RETRY_CONSECUTIVE,
                }
                return NudgeDecision(
                    fire=True,
                    kind="error_pattern",
                    rule=f"consecutive_errors>={ERROR_RETRY_CONSECUTIVE}",
                    message=SKILL_REVIEW_PROMPT,
                    payload=payload,
                )
        # Session-wide error count.
        if sess.error_count >= ERROR_SESSION_TOTAL:
            payload = {
                "session_error_count": sess.error_count,
                "threshold": ERROR_SESSION_TOTAL,
            }
            return NudgeDecision(
                fire=True,
                kind="error_pattern",
                rule=f"session_errors>={ERROR_SESSION_TOTAL}",
                message=SKILL_REVIEW_PROMPT,
                payload=payload,
            )
        return NudgeDecision(fire=False, kind="none", rule="err-below")

    # ------------------------------------------------------------
    # R4 stretch — repeated cross-session workflow (deferred)
    # ------------------------------------------------------------

    def detect_repeated_workflow(
        self, session_id: str, window: int = 5
    ) -> NudgeDecision:
        """Deferred. Returns fire=False; tests mark as xfail."""
        return NudgeDecision(fire=False, kind="none", rule="r4-deferred")

    # ------------------------------------------------------------
    # Persistence helper — hook calls this after ``decide_on_stop``
    # returns fire=True.
    # ------------------------------------------------------------

    def persist_nudge(
        self, session_id: str, decision: NudgeDecision
    ) -> int:
        if not decision.fire:
            return 0
        row = NudgeRow(
            id=None,
            session_id=session_id,
            ts=utc_iso_now(),
            kind=decision.kind,
            rule=decision.rule,
            payload_json=json.dumps(
                decision.payload, ensure_ascii=False, sort_keys=True
            ),
            delivered=False,
            synth_file=None,
        )
        nudge_id = self.store.insert_nudge(row)
        # R1 fired → reset the counter so we don't re-fire next Stop.
        if decision.kind == "skill_review":
            self.store.reset_iters_since_skill(session_id)
        return nudge_id


__all__ = [
    "NudgeDecision",
    "NudgeEngine",
    "SKILL_NUDGE_INTERVAL",
    "TOOL_SEQUENCE_NUDGE_MIN",
    "ERROR_RETRY_CONSECUTIVE",
    "ERROR_SESSION_TOTAL",
    "SKILL_REVIEW_PROMPT",
]
