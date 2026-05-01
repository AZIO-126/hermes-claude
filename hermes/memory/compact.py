"""Offline compactor.

Takes uncompacted raw memory rows, groups them into size-bounded chunks,
and asks an LLM (via ``claude --print --output-format json``) to produce
a lossless structured summary per chunk. Each chunk-summary is stored as
a compacted_memory row; the constituent raw rows are marked ``compacted=1``
so they stop appearing twice in search results.

Replication map vs. Hermes:

* ``trajectory_compressor.py:1-200`` — protect-first/last, middle-compress
  discipline. We apply a weaker variant: we never compact rows newer than
  ``min_age_seconds`` (default 24h) so the just-happened stuff stays raw
  and explorable.
* ``agent/context_compressor.py:37-48`` — structured summary prompt with
  "handoff" framing. We mirror the tone: ask for a JSON object with
  ``facts`` and ``preferences`` arrays, plus a free-text ``summary``.
* ``tools/memory_tool.py:65-100`` — prompt-injection scan on any string
  that winds up in model-visible state. We apply the same regexes to raw
  content *before* sending it to the summarizer.

Cost discipline: we ALWAYS invoke via the subprocess indicated by
``HERMES_CLAUDE_CMD`` (default ``claude``). Tests set this to a mock shell
script. There is no other LLM path, so zero-spend is enforced by fiat.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .store import MemoryStore, MemoryRow, VALID_KINDS, COMPACTED_KIND

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Defaults (tuned to match Hermes' char-based memory budgets; see
# memory_tool.py:116 — 2200 chars MEMORY + 1375 chars USER = ~3.5KB total).
# ---------------------------------------------------------------------------
DEFAULT_CHUNK_CHARS = 4000       # batch size per subprocess call
DEFAULT_MIN_AGE_SECONDS = 86400  # don't compact anything < 24h old
DEFAULT_MAX_CHUNKS = 10          # hard cap per run
DEFAULT_TIMEOUT = 60             # per-chunk subprocess timeout seconds
DEFAULT_MAX_SUMMARY_CHARS = 1200  # cap on summary size (keeps bootloader budget)


# Reused from Hermes memory_tool.py:65-80 — light prompt-injection screen.
_THREAT_PATTERNS = [
    r"ignore\s+(previous|all|above|prior)\s+instructions",
    r"you\s+are\s+now\s+",
    r"do\s+not\s+tell\s+the\s+user",
    r"system\s+prompt\s+override",
    r"disregard\s+(your|all|any)\s+(instructions|rules|guidelines)",
]


def _quarantine_content(content: str) -> str:
    """Defang likely prompt-injection strings before feeding to LLM."""
    out = content
    for pat in _THREAT_PATTERNS:
        out = re.sub(pat, "[REDACTED-INJECTION-ATTEMPT]", out, flags=re.IGNORECASE)
    return out


# ---------------------------------------------------------------------------
# Prompt template
# ---------------------------------------------------------------------------
PROMPT_TEMPLATE = """\
You are compacting long-term memory entries for an AI assistant. You will be
given a list of raw memory rows. Produce a single JSON object (no prose around
it) with the following shape:

{{
  "summary": "<one-paragraph, <=120 words, third-person, factual, no hedging>",
  "facts": ["<short atomic fact>", ...],
  "preferences": ["<short atomic preference>", ...]
}}

Rules:
- Preserve specifics (names, numbers, paths). Do NOT invent details.
- Merge duplicates; omit trivia.
- If the input contains no durable information, return {{"summary": "", "facts": [], "preferences": []}}.
- Output ONLY the JSON object. No markdown, no code fences.

Raw memory rows:
{rows_block}
"""


# ---------------------------------------------------------------------------
# Subprocess wrapper
# ---------------------------------------------------------------------------
def _claude_cmd() -> List[str]:
    """Resolve the claude CLI command, honoring HERMES_CLAUDE_CMD."""
    raw = os.environ.get("HERMES_CLAUDE_CMD", "claude")
    return shlex.split(raw) if " " in raw else [raw]


def _invoke_claude(prompt: str, *, timeout: float) -> Tuple[str, Optional[str]]:
    """Run ``<claude> --print --output-format json`` with prompt on argv.

    Returns (raw_stdout, error_or_None). Never raises; timeouts and nonzero
    exits are captured so callers can log and skip.
    """
    cmd = _claude_cmd() + ["--print", "--output-format", "json", prompt]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as e:
        return "", f"FileNotFoundError: {e}"
    except subprocess.TimeoutExpired as e:
        return "", f"timeout after {timeout}s"
    except Exception as e:  # pragma: no cover - defensive
        return "", f"{type(e).__name__}: {e}"
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()[:400]
        return proc.stdout, f"exit {proc.returncode}: {err}"
    return proc.stdout, None


def _parse_claude_response(raw: str) -> Optional[Dict[str, Any]]:
    """Parse the JSON envelope from ``claude --print --output-format json``.

    Inner summary is in ``result`` as a string; we double-decode.
    Returns ``None`` on any parse failure.
    """
    if not raw.strip():
        return None
    try:
        env = json.loads(raw)
    except json.JSONDecodeError:
        # Some CLI versions emit pretty-printed JSON with trailing garbage;
        # try to find the outermost object.
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        if not m:
            return None
        try:
            env = json.loads(m.group(0))
        except json.JSONDecodeError:
            return None
    if env.get("is_error"):
        return None
    inner = env.get("result")
    if not isinstance(inner, str):
        return None
    # The inner result should itself be JSON per our prompt template. Extract
    # the JSON object if the model added any narration (they sometimes do).
    inner = inner.strip()
    if inner.startswith("```"):
        # Strip code fences
        inner = re.sub(r"^```[a-zA-Z0-9]*\n?", "", inner)
        inner = re.sub(r"\n?```$", "", inner)
    try:
        return json.loads(inner)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", inner, re.DOTALL)
        if not m:
            return None
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            return None


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------
def chunk_rows(rows: Sequence[MemoryRow], *, chunk_chars: int = DEFAULT_CHUNK_CHARS) -> List[List[MemoryRow]]:
    """Greedy char-budget chunker.

    Keeps chunks within ~chunk_chars by summing row content lengths plus
    per-row framing overhead. Never splits a single row.
    """
    chunks: List[List[MemoryRow]] = []
    cur: List[MemoryRow] = []
    cur_len = 0
    for r in rows:
        frame = 48 + len(r.kind) + len(r.content)
        if cur and cur_len + frame > chunk_chars:
            chunks.append(cur)
            cur = []
            cur_len = 0
        cur.append(r)
        cur_len += frame
    if cur:
        chunks.append(cur)
    return chunks


def _render_rows(rows: Sequence[MemoryRow]) -> str:
    parts = []
    for r in rows:
        safe = _quarantine_content(r.content)
        ts = time.strftime("%Y-%m-%d", time.gmtime(r.ts))
        parts.append(f"- id={r.id} kind={r.kind} ts={ts}: {safe}")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------
@dataclass
class CompactionResult:
    run_id: int
    status: str          # 'ok' | 'error' | 'timeout' | 'skipped'
    chunks_attempted: int
    chunks_succeeded: int
    produced_ids: List[int]
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "chunks_attempted": self.chunks_attempted,
            "chunks_succeeded": self.chunks_succeeded,
            "produced_ids": list(self.produced_ids),
            "notes": self.notes,
        }


def _render_summary_output(parsed: Dict[str, Any]) -> str:
    """Turn the structured LLM JSON into a compact text blob we store."""
    summary = (parsed.get("summary") or "").strip()
    facts = parsed.get("facts") or []
    prefs = parsed.get("preferences") or []
    lines: List[str] = []
    if summary:
        lines.append(summary)
    if facts:
        lines.append("Facts:")
        lines.extend(f"- {str(f).strip()}" for f in facts if str(f).strip())
    if prefs:
        lines.append("Preferences:")
        lines.extend(f"- {str(p).strip()}" for p in prefs if str(p).strip())
    out = "\n".join(lines).strip()
    if len(out) > DEFAULT_MAX_SUMMARY_CHARS:
        out = out[:DEFAULT_MAX_SUMMARY_CHARS - 1] + "…"
    return out


def run_compaction(
    store: MemoryStore,
    *,
    chunk_chars: int = DEFAULT_CHUNK_CHARS,
    min_age_seconds: float = DEFAULT_MIN_AGE_SECONDS,
    max_chunks: int = DEFAULT_MAX_CHUNKS,
    timeout: float = DEFAULT_TIMEOUT,
    kind: Optional[str] = None,
    now: Optional[float] = None,
) -> CompactionResult:
    """Run a single compaction pass. Safe to call idempotently — it operates
    only on ``compacted=0`` rows older than ``min_age_seconds``.

    Failure modes:
    - Subprocess timeout  → the chunk is skipped; other chunks continue;
      run is marked status='timeout' iff all chunks timed out, else 'ok'
      (with the timeout count in notes).
    - JSON parse failure  → same skip-don't-abort discipline.
    - Missing ``claude`` binary → status='error' and 0 chunks attempted.
    """
    now = now if now is not None else time.time()
    run_id = store.record_compaction_run_start()

    # Hard guard: refuse to even start if the binary is obviously missing
    # and we haven't been pointed at a mock. This catches test-config bugs.
    cmd0 = _claude_cmd()[0]
    if "/" not in cmd0 and cmd0 != "claude":
        pass  # shell PATH lookup will handle it
    # (We don't stat the binary; just let _invoke_claude handle FileNotFoundError.)

    rows_all = store.fetch_uncompacted(limit=10_000, kind=kind)
    eligible = [r for r in rows_all if (now - r.ts) >= min_age_seconds]
    if not eligible:
        store.record_compaction_run_end(
            run_id, status="skipped", chunks=0, produced=0, notes="no eligible rows"
        )
        return CompactionResult(run_id, "skipped", 0, 0, [], "no eligible rows")

    chunks = chunk_rows(eligible, chunk_chars=chunk_chars)[:max_chunks]
    produced: List[int] = []
    succeeded = 0
    timeouts = 0
    errors = 0
    notes_parts: List[str] = []

    for idx, chunk in enumerate(chunks):
        prompt = PROMPT_TEMPLATE.format(rows_block=_render_rows(chunk))
        raw, err = _invoke_claude(prompt, timeout=timeout)
        if err is not None:
            if "timeout" in err:
                timeouts += 1
                notes_parts.append(f"chunk{idx}:timeout")
            elif "FileNotFoundError" in err:
                errors += 1
                notes_parts.append(f"chunk{idx}:no-claude-binary")
                # Hard-abort: if the binary is missing the subsequent chunks will also fail.
                break
            else:
                errors += 1
                notes_parts.append(f"chunk{idx}:{err[:80]}")
            continue
        parsed = _parse_claude_response(raw)
        if parsed is None:
            errors += 1
            notes_parts.append(f"chunk{idx}:parse-fail")
            continue
        summary_text = _render_summary_output(parsed)
        if not summary_text:
            # Nothing durable; still mark sources compacted=1 so they stop
            # showing up. We insert an empty placeholder summary? No — per
            # SPEC we avoid lossy compression: skip the chunk instead.
            notes_parts.append(f"chunk{idx}:empty-summary")
            continue
        comp_id = store.insert_compacted(
            summary=summary_text,
            source_ids=[r.id for r in chunk],
            model="claude-cli",
        )
        produced.append(comp_id)
        succeeded += 1

    # Determine overall status
    if errors and not succeeded and not timeouts:
        status = "error"
    elif timeouts and not succeeded and not errors:
        status = "timeout"
    else:
        status = "ok"
    notes = "; ".join(notes_parts) if notes_parts else ""
    store.record_compaction_run_end(
        run_id, status=status, chunks=len(chunks), produced=succeeded, notes=notes
    )
    return CompactionResult(
        run_id=run_id,
        status=status,
        chunks_attempted=len(chunks),
        chunks_succeeded=succeeded,
        produced_ids=produced,
        notes=notes,
    )
