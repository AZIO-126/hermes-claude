"""Skill candidate synthesizer.

Takes a persisted ``NudgeRow`` and produces a draft ``commands/<name>.md``
file under ``drafts/``. Two modes (SPEC §6):

- ``rule`` (default)  — pure template fill, no subprocess.
- ``llm``             — shell out to ``claude --print`` with the
                         Hermes review prompt + trace summary.

Hermes references:
- Skill frontmatter schema: ``tools/skills_tool.py:28-46``.
- Review prompt (reused): ``run_agent.py:2351-2359``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .nudge import SKILL_REVIEW_PROMPT
from .store import NudgeRow, TraceStore, utc_iso_now

MAX_NAME_LEN = 64
MAX_DESCRIPTION_LEN = 1024
MAX_DRAFT_BYTES = 15 * 1024  # Hermes constraint (INTEGRATION_PLAN §2.2a)


def _claude_cmd() -> Optional[List[str]]:
    """Resolve the subprocess for ``claude --print``.

    Honors ``HERMES_CLAUDE_CMD`` — used by tests to swap in a fake.
    Returns ``None`` if no executable can be found; the synth then
    falls back to rule mode.
    """
    override = os.environ.get("HERMES_CLAUDE_CMD")
    if override:
        parts = shlex.split(override)
        return parts if parts else None
    # Default: try `claude --print` on PATH
    from shutil import which

    exe = which("claude")
    if exe:
        return [exe, "--print"]
    return None


def _synth_mode() -> str:
    raw = (os.environ.get("HERMES_SYNTH_MODE") or "rule").strip().lower()
    return raw if raw in {"rule", "llm"} else "rule"


# ---------------------------------------------------------------------
# Name / description heuristics
# ---------------------------------------------------------------------


_NAME_SANITIZE_RE = re.compile(r"[^a-z0-9]+")


def slug_from_names(names: List[str], fallback: str = "auto-skill") -> str:
    if not names:
        base = fallback
    else:
        # Take the 3 most-common tool names in order of first appearance.
        seen: List[str] = []
        for n in names:
            if n not in seen:
                seen.append(n)
        base = "-".join(seen[:3]).lower() or fallback
    base = _NAME_SANITIZE_RE.sub("-", base).strip("-") or fallback
    if len(base) > MAX_NAME_LEN - 8:  # leave room for suffix
        base = base[: MAX_NAME_LEN - 8]
    return base


def short_hash(text: str, n: int = 6) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:n]


# ---------------------------------------------------------------------
# Draft assembly
# ---------------------------------------------------------------------


@dataclass
class SynthResult:
    path: Path
    mode: str
    bytes_written: int


def build_frontmatter(
    *,
    name: str,
    description: str,
    nudge_id: int,
    platforms: Optional[List[str]] = None,
) -> str:
    name = name[:MAX_NAME_LEN]
    description = description[:MAX_DESCRIPTION_LEN].replace("\n", " ")
    plats = platforms or ["macos", "linux"]
    lines = [
        "---",
        f"name: {name}",
        f"description: {description}",
        "version: 0.1.0-draft",
        "platforms: [" + ", ".join(plats) + "]",
        "metadata:",
        "  hermes:",
        "    source: auto-synth",
        f"    nudge_id: {nudge_id}",
        f"    generated_at: {utc_iso_now()}",
        "---",
    ]
    return "\n".join(lines)


def _render_rule_body(
    *, nudge: NudgeRow, names: List[str]
) -> str:
    try:
        payload = json.loads(nudge.payload_json) if nudge.payload_json else {}
    except json.JSONDecodeError:
        payload = {}
    distinct = payload.get("distinct") or sorted(set(names))
    seq_repr = " → ".join(names[:10]) if names else "(no tool events captured)"
    heading = {
        "skill_review": "Skill review candidate",
        "tool_sequence": "Multi-tool workflow candidate",
        "error_pattern": "Error-retry workflow candidate",
    }.get(nudge.kind, "Candidate workflow")

    lines = [
        f"# {heading}",
        "",
        f"**Nudge kind:** `{nudge.kind}`",
        f"**Rule:** `{nudge.rule}`",
        f"**Session:** `{nudge.session_id}`",
        f"**Generated:** {nudge.ts}",
        "",
        "## Observed tool sequence (newest → oldest)",
        "",
        f"`{seq_repr}`",
        "",
        "## Distinct tools",
        "",
        "- " + "\n- ".join(distinct) if distinct else "- (none)",
        "",
        "## Suggested next steps",
        "",
        "1. Review the transcript for this session "
        f"(`{nudge.session_id}`) and identify the reusable sub-procedure.",
        "2. Rename this file to `commands/<kebab-name>.md` once the "
        "intent is clear.",
        "3. Replace this placeholder body with the actual instructions "
        "the next session should follow.",
        "",
        "## Review prompt (Hermes-compatible)",
        "",
        "> " + SKILL_REVIEW_PROMPT.replace("\n\n", "\n> \n> "),
        "",
    ]
    return "\n".join(lines)


def _run_claude_print(prompt: str, timeout_s: float = 30.0) -> Optional[str]:
    """Invoke ``claude --print`` and return stdout, or ``None`` on error.

    Never raises — caller falls back to rule mode.
    """
    cmd = _claude_cmd()
    if not cmd:
        return None
    try:
        proc = subprocess.run(
            cmd,
            input=prompt,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or "").strip()
    return out or None


def synthesize(
    *,
    store: TraceStore,
    nudge: NudgeRow,
    mode: Optional[str] = None,
) -> SynthResult:
    """Write a draft markdown file for ``nudge``; return paths/stats.

    Does not raise — on any failure it falls back to the rule-based
    body and writes that.
    """
    effective_mode = mode or _synth_mode()
    names_newest_first: List[str] = []
    try:
        names_newest_first = [
            t[0] for t in store.recent_tool_events(nudge.session_id, limit=20)
        ]
    except Exception:
        names_newest_first = []

    name = slug_from_names(
        names_newest_first,
        fallback={
            "skill_review": "review-and-save",
            "tool_sequence": "multi-tool-workflow",
            "error_pattern": "error-retry-workflow",
        }.get(nudge.kind, "auto-skill"),
    )
    suffix = short_hash(f"{nudge.id}:{nudge.session_id}:{nudge.ts}")
    filename = f"{name}-{suffix}.md"
    out_path = store.drafts_dir / filename

    description = {
        "skill_review": "Auto-generated skill review candidate from Hermes nudge.",
        "tool_sequence": "Multi-tool workflow detected during live session.",
        "error_pattern": "Retry-heavy workflow; consider codifying a skill.",
    }.get(nudge.kind, "Auto-generated workflow candidate.")

    rule_body = _render_rule_body(nudge=nudge, names=names_newest_first)

    llm_body: Optional[str] = None
    if effective_mode == "llm":
        prompt = (
            SKILL_REVIEW_PROMPT
            + "\n\n# Context\n"
            + f"Session: {nudge.session_id}\n"
            + f"Nudge kind: {nudge.kind}\n"
            + f"Rule: {nudge.rule}\n"
            + f"Observed tools (newest first): {names_newest_first[:20]}\n"
            + "\nDraft a short reusable skill in markdown body form. "
            + "Do not emit YAML frontmatter; we will prepend our own."
        )
        llm_body = _run_claude_print(prompt)

    frontmatter = build_frontmatter(
        name=name,
        description=description,
        nudge_id=nudge.id or 0,
    )
    body = llm_body if llm_body else rule_body
    doc = frontmatter + "\n\n" + body + "\n"
    if len(doc.encode("utf-8", errors="replace")) > MAX_DRAFT_BYTES:
        # Trim body, keep frontmatter intact. The budget subtracts the
        # frontmatter bytes, the "\n\n" separator, the trailing "\n",
        # and the "<!-- truncated -->" marker (17 bytes + leading
        # "\n\n" = 19) so we never overshoot MAX_DRAFT_BYTES.
        marker = "\n\n<!-- truncated -->"
        overhead = (
            len(frontmatter.encode("utf-8"))
            + 2  # "\n\n" between fm and body
            + 1  # trailing "\n"
            + len(marker.encode("utf-8"))
        )
        budget = max(0, MAX_DRAFT_BYTES - overhead)
        body_bytes = body.encode("utf-8", errors="replace")[:budget]
        body = body_bytes.decode("utf-8", errors="replace") + marker
        doc = frontmatter + "\n\n" + body + "\n"

    try:
        out_path.write_text(doc, encoding="utf-8")
    except OSError:
        # Last-ditch: write to /tmp so the caller still gets a path.
        out_path = Path("/tmp") / filename
        try:
            out_path.write_text(doc, encoding="utf-8")
        except OSError:
            # Return a sentinel; caller logs the failure.
            return SynthResult(path=out_path, mode=effective_mode, bytes_written=0)

    return SynthResult(
        path=out_path,
        mode="llm" if llm_body else "rule",
        bytes_written=len(doc.encode("utf-8", errors="replace")),
    )


__all__ = [
    "MAX_DRAFT_BYTES",
    "MAX_NAME_LEN",
    "MAX_DESCRIPTION_LEN",
    "SynthResult",
    "build_frontmatter",
    "slug_from_names",
    "synthesize",
]
