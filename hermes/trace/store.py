"""Trace store: JSONL append + SQLite index.

Implements §4 of SPEC.md. Append-optimized, deterministic, and
defensive — any exception is converted to an error log row, never
raised into the hook caller.

Hermes reference: ``run_agent.py:2775-2788`` (_save_trajectory) is the
closest analogue; we extend its JSONL schema with Nudge metadata.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

SCHEMA_VERSION = 1

# Redaction thresholds — tunable via env.
REDACT_PREVIEW_BYTES = int(os.environ.get("HERMES_REDACT_PREVIEW_BYTES", "512"))
REDACT_READ_BYTES = int(os.environ.get("HERMES_REDACT_READ_BYTES", "256"))
ROTATE_THRESHOLD_BYTES = int(
    os.environ.get("HERMES_TRACE_ROTATE_BYTES", str(10 * 1024 * 1024))
)

# Regex that catches the most common secrets-in-strings forms. Matches
# key=value / key: value / Authorization: Bearer <tok>. The
# ``Authorization`` variant with an optional ``Bearer``/``Token``
# prefix is handled first so we do not leave the raw token exposed.
_SECRET_RE_AUTHZ = re.compile(
    r"(?i)(authorization)"
    r"\s*[=:]\s*"
    r"(bearer|token|basic)?\s*"
    r"([A-Za-z0-9_\-.+/=]{6,})",
)
_SECRET_RE = re.compile(
    r"(?i)(api[_-]?key|secret|token|password|bearer)"
    r"\s*[=:]\s*"
    r"([A-Za-z0-9_\-.+/=]{6,})",
)


def default_trace_home() -> Path:
    """Return the trace home dir, respecting ``HERMES_TRACE_HOME``."""
    raw = os.environ.get("HERMES_TRACE_HOME")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".claude" / "hermes" / "trace"


def utc_iso_now() -> str:
    """ISO-8601 UTC with ms precision."""
    return datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + (
        f"{datetime.now(tz=timezone.utc).microsecond // 1000:03d}Z"
    )


def _redact(text: str, limit: int) -> Tuple[str, str]:
    """Return ``(preview, digest)`` for a raw string.

    - digest is sha256 of the full pre-truncation bytes
    - preview is regex-redacted + $HOME-replaced + byte-truncated
    """
    if text is None:
        return ("", "sha256:empty")
    if not isinstance(text, str):
        try:
            text = json.dumps(text, ensure_ascii=False, sort_keys=True)
        except Exception:
            text = str(text)
    raw_bytes = text.encode("utf-8", errors="replace")
    digest = "sha256:" + hashlib.sha256(raw_bytes).hexdigest()
    # HOME replace
    home = os.path.expanduser("~")
    if home and home != "/":
        text = text.replace(home, "~")
    # Secret scrub (authorization: bearer X first, then generic key=value)
    text = _SECRET_RE_AUTHZ.sub(
        lambda m: f"{m.group(1)}=<redacted>", text
    )
    text = _SECRET_RE.sub(lambda m: f"{m.group(1)}=<redacted>", text)
    # Truncate
    if len(text) > limit:
        text = text[: limit] + "...<truncated>"
    return (text, digest)


@dataclass
class TraceEvent:
    """A single PostToolUse row (JSONL line + SQLite row)."""

    schema_version: int
    ts: str
    session_id: str
    agent_id: Optional[str]
    agent_type: Optional[str]
    event: str
    tool_name: str
    tool_use_id: Optional[str]
    input_digest: str
    input_preview: str
    response_digest: str
    response_preview: str
    is_error: bool
    duration_ms: Optional[int]
    cwd: Optional[str]
    iters_since_skill_after: int

    def to_jsonl(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)


@dataclass
class SessionRow:
    session_id: str
    agent_id: Optional[str] = None
    agent_type: Optional[str] = None
    started_at: str = ""
    last_event_at: str = ""
    tool_call_count: int = 0
    error_count: int = 0
    iters_since_skill: int = 0
    cwd: Optional[str] = None
    summary_json: Optional[str] = None


@dataclass
class NudgeRow:
    id: Optional[int]
    session_id: str
    ts: str
    kind: str
    rule: str
    payload_json: str
    delivered: bool = False
    synth_file: Optional[str] = None


class TraceStore:
    """SQLite-backed trace index + JSONL tailer.

    A single long-lived instance per process. Hooks construct one per
    invocation (that's fine — SQLite open is ~1 ms in WAL mode with an
    existing db).
    """

    def __init__(self, home: Optional[Path] = None) -> None:
        self.home = Path(home) if home else default_trace_home()
        self.jsonl_dir = self.home / "jsonl"
        self.drafts_dir = self.home / "drafts"
        self.nudges_dir = self.home / "nudges"
        self.errors_log = self.home / "errors.log"
        self.db_path = self.home / "traces.db"
        for d in (self.home, self.jsonl_dir, self.drafts_dir, self.nudges_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._conn: Optional[sqlite3.Connection] = None

    # ------------------------------------------------------------------
    # SQLite

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        conn = sqlite3.connect(self.db_path, timeout=1.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        self._init_schema(conn)
        self._conn = conn
        return conn

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    @staticmethod
    def _init_schema(conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
              session_id         TEXT PRIMARY KEY,
              agent_id           TEXT,
              agent_type         TEXT,
              started_at         TEXT NOT NULL,
              last_event_at      TEXT NOT NULL,
              tool_call_count    INTEGER NOT NULL DEFAULT 0,
              error_count        INTEGER NOT NULL DEFAULT 0,
              iters_since_skill  INTEGER NOT NULL DEFAULT 0,
              cwd                TEXT,
              summary_json       TEXT
            );
            CREATE TABLE IF NOT EXISTS tool_events (
              id                 INTEGER PRIMARY KEY AUTOINCREMENT,
              session_id         TEXT NOT NULL,
              ts                 TEXT NOT NULL,
              tool_name          TEXT NOT NULL,
              tool_use_id        TEXT,
              is_error           INTEGER NOT NULL DEFAULT 0,
              duration_ms        INTEGER,
              input_digest       TEXT,
              input_preview      TEXT,
              response_digest    TEXT,
              response_preview   TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_tool_events_session
              ON tool_events (session_id, ts);
            CREATE INDEX IF NOT EXISTS idx_tool_events_tool
              ON tool_events (tool_name, ts);
            CREATE TABLE IF NOT EXISTS nudges (
              id                 INTEGER PRIMARY KEY AUTOINCREMENT,
              session_id         TEXT NOT NULL,
              ts                 TEXT NOT NULL,
              kind               TEXT NOT NULL,
              rule               TEXT NOT NULL,
              payload_json       TEXT NOT NULL,
              delivered          INTEGER NOT NULL DEFAULT 0,
              synth_file         TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_nudges_session
              ON nudges (session_id, ts);
            """
        )

    # ------------------------------------------------------------------
    # Session ops

    def upsert_session(
        self,
        session_id: str,
        *,
        agent_id: Optional[str],
        agent_type: Optional[str],
        cwd: Optional[str],
        ts: str,
        is_error: bool,
    ) -> SessionRow:
        conn = self._connect()
        row = conn.execute(
            "SELECT session_id, agent_id, agent_type, started_at, last_event_at,"
            " tool_call_count, error_count, iters_since_skill, cwd, summary_json"
            " FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            sess = SessionRow(
                session_id=session_id,
                agent_id=agent_id,
                agent_type=agent_type,
                started_at=ts,
                last_event_at=ts,
                tool_call_count=1,
                error_count=1 if is_error else 0,
                iters_since_skill=1,
                cwd=cwd,
            )
            conn.execute(
                "INSERT INTO sessions (session_id, agent_id, agent_type,"
                " started_at, last_event_at, tool_call_count, error_count,"
                " iters_since_skill, cwd) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    sess.session_id, sess.agent_id, sess.agent_type,
                    sess.started_at, sess.last_event_at,
                    sess.tool_call_count, sess.error_count,
                    sess.iters_since_skill, sess.cwd,
                ),
            )
            return sess
        sess = SessionRow(
            session_id=row[0], agent_id=row[1], agent_type=row[2],
            started_at=row[3], last_event_at=ts,
            tool_call_count=int(row[5]) + 1,
            error_count=int(row[6]) + (1 if is_error else 0),
            iters_since_skill=int(row[7]) + 1,
            cwd=row[8] or cwd,
            summary_json=row[9],
        )
        conn.execute(
            "UPDATE sessions SET last_event_at=?, tool_call_count=?,"
            " error_count=?, iters_since_skill=?, cwd=COALESCE(?, cwd)"
            " WHERE session_id=?",
            (
                sess.last_event_at, sess.tool_call_count, sess.error_count,
                sess.iters_since_skill, cwd, session_id,
            ),
        )
        return sess

    def reset_iters_since_skill(self, session_id: str) -> None:
        conn = self._connect()
        conn.execute(
            "UPDATE sessions SET iters_since_skill=0 WHERE session_id=?",
            (session_id,),
        )

    def get_session(self, session_id: str) -> Optional[SessionRow]:
        conn = self._connect()
        row = conn.execute(
            "SELECT session_id, agent_id, agent_type, started_at,"
            " last_event_at, tool_call_count, error_count,"
            " iters_since_skill, cwd, summary_json FROM sessions"
            " WHERE session_id=?",
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        return SessionRow(
            session_id=row[0], agent_id=row[1], agent_type=row[2],
            started_at=row[3], last_event_at=row[4],
            tool_call_count=int(row[5]), error_count=int(row[6]),
            iters_since_skill=int(row[7]), cwd=row[8],
            summary_json=row[9],
        )

    def set_summary(self, session_id: str, summary: Dict[str, Any]) -> None:
        conn = self._connect()
        conn.execute(
            "UPDATE sessions SET summary_json=? WHERE session_id=?",
            (json.dumps(summary, ensure_ascii=False, sort_keys=True), session_id),
        )

    # ------------------------------------------------------------------
    # Tool event ops

    def insert_tool_event(self, ev: TraceEvent) -> None:
        conn = self._connect()
        conn.execute(
            "INSERT INTO tool_events (session_id, ts, tool_name, tool_use_id,"
            " is_error, duration_ms, input_digest, input_preview,"
            " response_digest, response_preview)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                ev.session_id, ev.ts, ev.tool_name, ev.tool_use_id,
                1 if ev.is_error else 0, ev.duration_ms,
                ev.input_digest, ev.input_preview,
                ev.response_digest, ev.response_preview,
            ),
        )

    def recent_tool_events(
        self, session_id: str, limit: int = 50
    ) -> List[Tuple[str, bool, str]]:
        """Return ``(tool_name, is_error, ts)`` newest-first."""
        conn = self._connect()
        rows = conn.execute(
            "SELECT tool_name, is_error, ts FROM tool_events"
            " WHERE session_id=? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
        return [(r[0], bool(r[1]), r[2]) for r in rows]

    def session_tool_names_since(
        self, session_id: str, since_ts: str
    ) -> List[str]:
        conn = self._connect()
        rows = conn.execute(
            "SELECT tool_name FROM tool_events"
            " WHERE session_id=? AND ts>=? ORDER BY id ASC",
            (session_id, since_ts),
        ).fetchall()
        return [r[0] for r in rows]

    def last_write_or_edit_ts(self, session_id: str) -> Optional[str]:
        conn = self._connect()
        row = conn.execute(
            "SELECT ts FROM tool_events WHERE session_id=?"
            " AND tool_name IN ('Write','Edit','MultiEdit')"
            " ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return row[0] if row else None

    # ------------------------------------------------------------------
    # Nudge ops

    def insert_nudge(self, n: NudgeRow) -> int:
        conn = self._connect()
        cur = conn.execute(
            "INSERT INTO nudges (session_id, ts, kind, rule,"
            " payload_json, delivered, synth_file)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                n.session_id, n.ts, n.kind, n.rule, n.payload_json,
                1 if n.delivered else 0, n.synth_file,
            ),
        )
        return int(cur.lastrowid or 0)

    def mark_delivered(self, nudge_id: int, synth_file: Optional[str]) -> None:
        conn = self._connect()
        conn.execute(
            "UPDATE nudges SET delivered=1, synth_file=? WHERE id=?",
            (synth_file, nudge_id),
        )

    def list_nudges(
        self,
        session_id: Optional[str] = None,
        kind: Optional[str] = None,
        limit: int = 100,
    ) -> List[NudgeRow]:
        conn = self._connect()
        q = "SELECT id, session_id, ts, kind, rule, payload_json, delivered, synth_file FROM nudges"
        where: List[str] = []
        args: List[Any] = []
        if session_id:
            where.append("session_id=?")
            args.append(session_id)
        if kind:
            where.append("kind=?")
            args.append(kind)
        if where:
            q += " WHERE " + " AND ".join(where)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        rows = conn.execute(q, tuple(args)).fetchall()
        return [
            NudgeRow(
                id=int(r[0]), session_id=r[1], ts=r[2], kind=r[3],
                rule=r[4], payload_json=r[5], delivered=bool(r[6]),
                synth_file=r[7],
            )
            for r in rows
        ]

    # ------------------------------------------------------------------
    # JSONL appender

    def current_jsonl(self) -> Path:
        month = datetime.now(tz=timezone.utc).strftime("%Y-%m")
        # If a rotation sequence already exists use the latest; else base
        # on the month file.
        base = self.jsonl_dir / f"{month}.jsonl"
        return base

    def append_jsonl(self, line: str) -> Path:
        """Append one JSONL line with an fcntl advisory lock."""
        target = self.current_jsonl()
        # Rotate if the base file is already past the threshold.
        if target.exists() and target.stat().st_size >= ROTATE_THRESHOLD_BYTES:
            target = self._rotate(target)
        data = (line.rstrip("\n") + "\n").encode("utf-8", errors="replace")
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError:
                pass
            os.write(fd, data)
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)
        return target

    def _rotate(self, target: Path) -> Path:
        """Rename the current file to ``<base>-<seq>.jsonl`` and return a
        fresh path."""
        stem = target.stem
        seq = 1
        while True:
            candidate = target.with_name(f"{stem}-{seq:03d}.jsonl")
            if not candidate.exists():
                try:
                    target.rename(candidate)
                except FileNotFoundError:
                    pass
                return target  # new target is the same base name
            seq += 1
            if seq > 999:
                # Pathological: fall back to timestamp suffix.
                candidate = target.with_name(
                    f"{stem}-{int(time.time())}.jsonl"
                )
                try:
                    target.rename(candidate)
                except FileNotFoundError:
                    pass
                return target

    # ------------------------------------------------------------------
    # Error log

    def log_error(self, where: str, exc: BaseException) -> None:
        try:
            line = json.dumps(
                {
                    "ts": utc_iso_now(),
                    "where": where,
                    "type": exc.__class__.__name__,
                    "message": str(exc)[:500],
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            with open(self.errors_log, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            # Last-resort — we cannot let the hook crash here.
            pass


# ----------------------------------------------------------------------
# Convenience: read a JSONL file in a bounded, resilient way
# ----------------------------------------------------------------------


def iter_jsonl(path: Path) -> Iterable[Dict[str, Any]]:
    """Yield dicts from a JSONL file, skipping malformed lines."""
    if not path.exists():
        return
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


# ----------------------------------------------------------------------
# Factory helper used by hooks
# ----------------------------------------------------------------------


def build_trace_event(
    *,
    hook_payload: Dict[str, Any],
    iters_since_skill_after: int,
) -> TraceEvent:
    """Normalize a PostToolUse stdin payload into a ``TraceEvent``."""
    tool_input = hook_payload.get("tool_input") or {}
    tool_response = hook_payload.get("tool_response") or {}
    tool_name = hook_payload.get("tool_name") or "<unknown>"
    tool_use_id = hook_payload.get("tool_use_id")
    session_id = hook_payload.get("session_id") or "<unknown>"
    cwd = hook_payload.get("cwd")
    agent_id = hook_payload.get("agent_id")
    agent_type = hook_payload.get("agent_type")

    raw_input = (
        json.dumps(tool_input, ensure_ascii=False, sort_keys=True)
        if isinstance(tool_input, (dict, list))
        else str(tool_input)
    )

    # Tool responses can be dict / list / str. Pull a stable JSON.
    if isinstance(tool_response, (dict, list)):
        raw_response = json.dumps(
            tool_response, ensure_ascii=False, sort_keys=True
        )
    else:
        raw_response = str(tool_response)

    # Read-specific truncation
    preview_limit = REDACT_PREVIEW_BYTES
    if tool_name == "Read":
        preview_limit = REDACT_READ_BYTES

    input_preview, input_digest = _redact(raw_input, REDACT_PREVIEW_BYTES)
    response_preview, response_digest = _redact(raw_response, preview_limit)

    is_error = bool(
        (isinstance(tool_response, dict) and tool_response.get("is_error"))
        or (isinstance(tool_response, dict) and tool_response.get("error"))
    )

    duration_ms = None
    if isinstance(tool_response, dict):
        d = tool_response.get("duration_ms")
        if isinstance(d, (int, float)):
            duration_ms = int(d)

    return TraceEvent(
        schema_version=SCHEMA_VERSION,
        ts=utc_iso_now(),
        session_id=session_id,
        agent_id=agent_id,
        agent_type=agent_type,
        event="post_tool_use",
        tool_name=tool_name,
        tool_use_id=tool_use_id,
        input_digest=input_digest,
        input_preview=input_preview,
        response_digest=response_digest,
        response_preview=response_preview,
        is_error=is_error,
        duration_ms=duration_ms,
        cwd=cwd,
        iters_since_skill_after=iters_since_skill_after,
    )


__all__ = [
    "SCHEMA_VERSION",
    "ROTATE_THRESHOLD_BYTES",
    "REDACT_PREVIEW_BYTES",
    "REDACT_READ_BYTES",
    "TraceEvent",
    "SessionRow",
    "NudgeRow",
    "TraceStore",
    "build_trace_event",
    "default_trace_home",
    "iter_jsonl",
    "utc_iso_now",
]
