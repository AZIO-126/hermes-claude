"""Candidate pool: read skills and commands from ~/.claude/.

READ-ONLY. This module never writes to ~/.claude/ under any circumstance.
All writes go to hermes/evolution/proposals/ via proposals.py.

Candidate representation closely mirrors Hermes' `load_skill`
(hermes-gepa/evolution/skills/skill_module.py:14-56) — same frontmatter
split on `---` markers, same `name`/`description` extraction. We add:
- frontmatter_raw (byte-preserving source) so we can reassemble without
  losing quote styles
- full `raw` text for diffing
- a parsed `frontmatter` dict with a narrowly-scoped YAML-lite parser
  (no PyYAML since spec pins stdlib only)

Structural validation mirrors the Hermes constraint
(`hermes-gepa/evolution/core/constraints.py:150-174`): YAML frontmatter
opens with ---, contains `name:` and `description:`.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)


@dataclass
class Candidate:
    path: Path
    raw: str
    frontmatter_raw: str  # byte-preserving source between --- markers
    frontmatter: dict  # parsed fields (str -> str|list[str])
    body: str
    name: str
    description: str
    kind: str = "skill"  # "skill" or "command"

    @property
    def body_len(self) -> int:
        return len(self.body)


# ---------------------------------------------------------------------------
# Frontmatter parsing (YAML-lite, stdlib-only)
# ---------------------------------------------------------------------------

_FRONTMATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?(.*)$", re.DOTALL)


class FrontmatterError(ValueError):
    """Raised when frontmatter cannot be safely parsed."""


def parse_frontmatter(raw: str) -> tuple[str, dict, str]:
    """Split a file into (frontmatter_raw, frontmatter_dict, body).

    Handles a narrow subset of YAML that covers Claude Code skill metadata:
    - `key: value` (string scalar)
    - `key: "quoted value"` or `key: 'value'`
    - `key: [a, b, c]` (flow-sequence of strings)
    - `key:` followed by indented `  - item` lines (block list) for
      small value lists (platforms, tags).

    Everything else is preserved in frontmatter_raw but NOT exposed in the
    parsed dict. Callers that need an unsupported field must read
    frontmatter_raw.

    Raises FrontmatterError if the file has no frontmatter delimiters.
    """
    m = _FRONTMATTER_RE.match(raw.lstrip("\ufeff"))
    if not m:
        raise FrontmatterError("No YAML frontmatter block found (expected ---\\n...\\n---)")

    fm_raw = m.group(1)
    body = m.group(2)

    parsed: dict = {}
    lines = fm_raw.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        # key: value pattern
        if ":" not in line:
            i += 1
            continue
        key, _, rest = line.partition(":")
        key = key.strip()
        rest = rest.strip()
        if rest == "":
            # Possibly a block list — look ahead
            j = i + 1
            items: list[str] = []
            while j < len(lines):
                sub = lines[j]
                sub_stripped = sub.strip()
                if sub.startswith("  - ") or sub.startswith("\t- "):
                    items.append(sub_stripped[2:].strip().strip('"').strip("'"))
                    j += 1
                elif sub_stripped == "":
                    j += 1
                    continue
                else:
                    break
            if items:
                parsed[key] = items
                i = j
                continue
            parsed[key] = ""
            i += 1
            continue
        if rest.startswith("[") and rest.endswith("]"):
            inner = rest[1:-1]
            items = [
                x.strip().strip('"').strip("'")
                for x in inner.split(",")
                if x.strip()
            ]
            parsed[key] = items
        else:
            # Strip matched quotes
            if (rest.startswith('"') and rest.endswith('"')) or (
                rest.startswith("'") and rest.endswith("'")
            ):
                rest = rest[1:-1]
            parsed[key] = rest
        i += 1

    return fm_raw, parsed, body


def load_candidate(path: Path, *, kind: str = "skill") -> Candidate:
    """Load a skill/command file from disk (read-only).

    Raises FileNotFoundError if path does not exist.
    Raises FrontmatterError if frontmatter cannot be parsed.
    """
    raw = path.read_text(encoding="utf-8")
    fm_raw, fm, body = parse_frontmatter(raw)
    name = str(fm.get("name", "")).strip()
    description = str(fm.get("description", "")).strip()
    return Candidate(
        path=path,
        raw=raw,
        frontmatter_raw=fm_raw,
        frontmatter=fm,
        body=body,
        name=name,
        description=description,
        kind=kind,
    )


# ---------------------------------------------------------------------------
# Enumeration — READ-ONLY walk of ~/.claude/commands/ and skills/
# ---------------------------------------------------------------------------

def enumerate_candidates(
    skills_roots: list[Path] | None = None,
    commands_roots: list[Path] | None = None,
) -> list[Candidate]:
    """Return every loadable Candidate across provided roots.

    Skips files that fail frontmatter parse (logged silently — the daemon
    caller logs these). Passes through all I/O errors except FileNotFoundError
    on the root directory itself.
    """
    results: list[Candidate] = []

    for root in (skills_roots or []):
        if not root.exists():
            log.warning("skills root does not exist, skipping: %s", root)
            continue
        # Skills can live as either root/<name>.md (flat) or root/<name>/SKILL.md
        # We support both patterns, mirroring Hermes' find_skill behavior.
        for p in sorted(root.rglob("*.md")):
            try:
                c = load_candidate(p, kind="skill")
                results.append(c)
            except (FrontmatterError, OSError):
                continue

    for root in (commands_roots or []):
        if not root.exists():
            log.warning("commands root does not exist, skipping: %s", root)
            continue
        for p in sorted(root.rglob("*.md")):
            try:
                c = load_candidate(p, kind="command")
                results.append(c)
            except (FrontmatterError, OSError):
                continue

    return results


# ---------------------------------------------------------------------------
# Structural validation (mirrors Hermes constraints.py:150-174)
# ---------------------------------------------------------------------------

def validate_structure(raw_text: str) -> list[str]:
    """Return list of structural problems. Empty list = valid.

    Mirrors ConstraintValidator._check_skill_structure
    (hermes-gepa/evolution/core/constraints.py:150-174):
    - must start with YAML frontmatter delimiter
    - must have `name:` field
    - must have `description:` field
    """
    problems: list[str] = []
    try:
        fm_raw, fm, body = parse_frontmatter(raw_text)
    except FrontmatterError as e:
        problems.append(str(e))
        return problems

    if not str(fm.get("name", "")).strip():
        problems.append("missing 'name' field in frontmatter")
    if not str(fm.get("description", "")).strip():
        problems.append("missing 'description' field in frontmatter")
    if not body.strip():
        problems.append("body is empty")
    return problems


def reassemble(frontmatter_raw: str, new_body: str) -> str:
    """Rebuild a full skill file from (preserved) frontmatter + mutated body.

    Matches Hermes' reassemble_skill (hermes-gepa/evolution/skills/skill_module.py:117-123)
    with a trailing newline for POSIX compliance.
    """
    body = new_body.strip()
    return f"---\n{frontmatter_raw}\n---\n\n{body}\n"


def default_claude_dirs() -> tuple[list[Path], list[Path]]:
    """Return (skills_roots, commands_roots) for the user's installed Claude Code.

    Does NOT create or modify anything. Returns the standard locations; caller
    checks existence.
    """
    home = Path.home()
    return (
        [home / ".claude" / "skills"],
        [home / ".claude" / "commands"],
    )


def filter_by_frontmatter_policy(
    candidates: list[Candidate],
    *,
    platform: Optional[str] = None,
    exclude_visibility: tuple[str, ...] = ("hidden",),
) -> list[Candidate]:
    """Respect frontmatter `platforms:` and `visibility:` fields.

    Mirrors Hermes skill conditional loading (hermes-gepa/evolution/... via
    tools/skills_tool.py:28-46). Platform filter: if skill declares
    `platforms: [...]` and `platform` is not in the list, skip.
    """
    out: list[Candidate] = []
    for c in candidates:
        plats = c.frontmatter.get("platforms")
        if plats and platform and platform not in plats:
            continue
        vis = str(c.frontmatter.get("visibility", "")).lower()
        if vis and vis in exclude_visibility:
            continue
        out.append(c)
    return out
