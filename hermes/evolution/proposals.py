"""Proposal writer and reader.

Writes proposals to `proposals_root/<timestamp>-<skill-name>/` with:
- ORIGINAL.md  — byte-exact copy of the skill at mutation time
- MUTANT.md    — full reassembled candidate
- DIFF.patch   — unified diff (difflib, stdlib)
- EVAL.json    — axis scores + judge reliability metrics
- RATIONALE.md — one-page human summary

apply_proposal() copies MUTANT.md to the original skill path. This is the
ONLY code path that writes outside hermes/evolution/. It requires explicit
yes=True and exists primarily so the user can review and apply via CLI —
the daemon NEVER calls it on its own (see daemon.py; it only calls write_*).

See SPEC.md §7 for the safety rationale.
"""

from __future__ import annotations

import difflib
import json
import re
import shutil
import time
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, Iterable, Optional


_TIMESTAMP_FMT = "%Y%m%d-%H%M%S"


def _slugify(name: str) -> str:
    """Safe filename component: keep alnum, dash, underscore. Max 64 chars."""
    s = re.sub(r"[^A-Za-z0-9_-]+", "-", name or "unnamed").strip("-")
    return s[:64] or "unnamed"


def _to_jsonable(obj: Any) -> Any:
    """Recursively convert dataclasses & Paths so json.dumps handles them."""
    if is_dataclass(obj):
        return _to_jsonable(asdict(obj))
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {k: _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(v) for v in obj]
    return obj


def _compute_diff(original: str, mutant: str, original_name: str) -> str:
    """Generate a unified diff. Empty string if identical."""
    a = original.splitlines(keepends=True)
    b = mutant.splitlines(keepends=True)
    if a == b:
        return ""
    return "".join(
        difflib.unified_diff(
            a, b,
            fromfile=f"a/{original_name}",
            tofile=f"b/{original_name}",
            n=3,
        )
    )


def write_proposal(
    proposals_root: Path,
    *,
    skill_name: str,
    skill_path: Path,
    original_raw: str,
    mutant_raw: str,
    evaluation: dict,
    operator: str,
    rationale: str,
    timestamp: Optional[str] = None,
) -> Path:
    """Write the 5-file proposal bundle. Returns the proposal directory.

    Args:
        proposals_root: the `hermes/evolution/proposals/` directory.
        skill_name: the skill's `name:` frontmatter field (not the filename).
        skill_path: absolute path to the original skill file.
        original_raw: full text of the original skill.
        mutant_raw: full text of the mutant (already reassembled with frontmatter).
        evaluation: dict — typically the JSONable form of an EvalResult plus axes.
        operator: which mutation operator produced this mutant.
        rationale: human-facing paragraph explaining why this proposal exists.
        timestamp: override for testing; default = now in UTC.

    Atomic-ish: writes to a temp sibling dir then renames. If any file fails,
    partial dir is removed. Caller handles exceptions.
    """
    ts = timestamp or time.strftime(_TIMESTAMP_FMT, time.gmtime())
    slug = _slugify(skill_name or skill_path.stem)
    final = proposals_root / f"{ts}-{slug}"
    work = proposals_root / f".{ts}-{slug}.tmp"

    proposals_root.mkdir(parents=True, exist_ok=True)
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)

    try:
        (work / "ORIGINAL.md").write_text(original_raw, encoding="utf-8")
        (work / "MUTANT.md").write_text(mutant_raw, encoding="utf-8")

        diff = _compute_diff(original_raw, mutant_raw, skill_path.name)
        (work / "DIFF.patch").write_text(diff, encoding="utf-8")

        eval_payload = {
            "skill_name": skill_name,
            "skill_path": str(skill_path),
            "operator": operator,
            "timestamp": ts,
            **_to_jsonable(evaluation),
        }
        (work / "EVAL.json").write_text(
            json.dumps(eval_payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

        (work / "RATIONALE.md").write_text(rationale.rstrip() + "\n", encoding="utf-8")

        # Atomic swap if final exists (unlikely — timestamp+slug unique)
        if final.exists():
            shutil.rmtree(final)
        work.rename(final)
        return final
    except BaseException:
        # Cleanup on any failure
        if work.exists():
            shutil.rmtree(work, ignore_errors=True)
        raise


def list_proposals(proposals_root: Path) -> list[dict]:
    """Enumerate proposals. Returns newest-first list of metadata dicts."""
    if not proposals_root.exists():
        return []
    out: list[dict] = []
    for d in sorted(proposals_root.iterdir(), reverse=True):
        if not d.is_dir() or d.name.startswith("."):
            continue
        eval_file = d / "EVAL.json"
        meta: dict = {
            "id": d.name,
            "path": str(d),
            "mutant_present": (d / "MUTANT.md").exists(),
            "diff_nonempty": (d / "DIFF.patch").exists() and (d / "DIFF.patch").stat().st_size > 0,
        }
        if eval_file.exists():
            try:
                meta.update(json.loads(eval_file.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                meta["eval_parse_error"] = True
        out.append(meta)
    return out


def apply_proposal(
    proposal_dir: Path,
    *,
    yes: bool = False,
    dry_run: bool = False,
) -> Path:
    """Copy MUTANT.md to the skill's real path.

    This is the ONLY write to ~/.claude/ in the entire module. It is gated
    behind yes=True; the CLI surface requires --yes explicitly. dry_run=True
    returns the target path without writing.

    Returns the target path that was (or would be) written.

    Raises:
        FileNotFoundError: if MUTANT.md or EVAL.json missing.
        PermissionError: if yes=False (refuses silent overwrite).
        ValueError: if EVAL.json does not carry a skill_path.
    """
    mutant = proposal_dir / "MUTANT.md"
    eval_file = proposal_dir / "EVAL.json"
    if not mutant.exists():
        raise FileNotFoundError(f"MUTANT.md missing in {proposal_dir}")
    if not eval_file.exists():
        raise FileNotFoundError(f"EVAL.json missing in {proposal_dir}")

    meta = json.loads(eval_file.read_text(encoding="utf-8"))
    target_str = meta.get("skill_path")
    if not target_str:
        raise ValueError("EVAL.json does not carry skill_path")
    target = Path(target_str)

    if dry_run:
        return target

    if not yes:
        raise PermissionError(
            "apply_proposal requires yes=True (CLI surface requires --yes)"
        )

    # Write atomically via temp file + rename.
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".hermes-evolution.tmp")
    tmp.write_text(mutant.read_text(encoding="utf-8"), encoding="utf-8")
    tmp.replace(target)
    return target
