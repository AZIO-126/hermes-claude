"""SQLite storage layer for Hermes Memory MCP.

This module implements the raw + compacted memory tables, the FTS5 virtual
table, and the write-lock discipline used across all entry points
(MCP server, compactor, CLI, bootloader).

Design cites and adapts:

* Hermes ``tools/memory_tool.py`` lines 105-178 — file-lock helper using
  ``fcntl.flock`` with a ``.lock`` sidecar file so the data file can still
  be atomically renamed. We mirror this discipline at the SQLite DB level:
  SQLite's own WAL + BEGIN IMMEDIATE handles intra-DB concurrency, but we
  additionally serialize *write sessions* across sibling processes using
  a sidecar lock to avoid write-skew when a single logical operation spans
  multiple statements (e.g. compaction pass). The lock is an *optional*
  coarse gate; if fcntl is unavailable we degrade to SQLite-only.
* Hermes ``website/docs/developer-guide/session-storage.md`` lines 101-126 —
  FTS5 external-content table kept in sync via AFTER INSERT/UPDATE/DELETE
  triggers. We use the same pattern for ``raw_memory``. Compacted rows go
  into a second table that shares one unified FTS5 index (via a ``source``
  column UNINDEXED) so a single query touches both strata.
* Hermes ``agent/memory_manager.py`` lines 178-195 — prefetch-then-render
  composition. Our ``search`` returns structured rows; the bootloader
  composes them into a system-prompt block.

No external dependencies: pure Python 3.9+ stdlib (sqlite3 + fcntl).
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

try:
    import fcntl  # Unix-only; macOS has it
except ImportError:  # pragma: no cover - Windows fallback unused here
    fcntl = None  # type: ignore

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Kinds taxonomy (enforced at the store boundary)
# ---------------------------------------------------------------------------
# Kept deliberately small; see SPEC.md §Storage Schema for rationale.
VALID_KINDS = frozenset({
    "fact",              # durable objective fact (e.g. "user timezone is PDT")
    "preference",        # subjective user preference
    "project_state",     # ongoing project context
    "episodic",          # something that happened in a session
    "skill_note",        # lesson learned while executing a skill
    "error_resolution",  # root cause + fix for a previously-seen error
    "user_profile",      # identity/bio-level facts
})

# Compacted memory has its own kind (source entries are referenced by id).
COMPACTED_KIND = "compacted"

# ---------------------------------------------------------------------------
# Schema DDL
# ---------------------------------------------------------------------------
SCHEMA_VERSION = 1

_DDL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS raw_memory (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT    NOT NULL,
    content    TEXT    NOT NULL,
    meta       TEXT    NOT NULL DEFAULT '{}',   -- JSON object
    ts         REAL    NOT NULL,                -- unix epoch seconds
    dedup_key  TEXT    NOT NULL,                -- sha-ish stable hash of (kind,content)
    compacted  INTEGER NOT NULL DEFAULT 0       -- 1 once rolled into a compacted row
);

CREATE INDEX IF NOT EXISTS idx_raw_memory_kind_ts
    ON raw_memory(kind, ts DESC);
CREATE INDEX IF NOT EXISTS idx_raw_memory_compacted
    ON raw_memory(compacted, ts DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_raw_memory_dedup
    ON raw_memory(dedup_key);

CREATE TABLE IF NOT EXISTS compacted_memory (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    summary    TEXT    NOT NULL,
    source_ids TEXT    NOT NULL,                -- JSON array of raw_memory.id
    source_count INTEGER NOT NULL,
    ts         REAL    NOT NULL,
    model      TEXT    NOT NULL DEFAULT 'claude-cli'
);

CREATE INDEX IF NOT EXISTS idx_compacted_ts
    ON compacted_memory(ts DESC);

CREATE TABLE IF NOT EXISTS compaction_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  REAL NOT NULL,
    ended_at    REAL,
    status      TEXT NOT NULL,          -- 'ok' | 'timeout' | 'error' | 'skipped'
    chunks      INTEGER NOT NULL DEFAULT 0,
    produced    INTEGER NOT NULL DEFAULT 0,
    notes       TEXT
);

-- Unified FTS5 index over both strata. `source` is UNINDEXED so it can
-- discriminate (raw vs compacted) without bloating the inverted index.
-- `rowid` encodes both source and row: raw rows use id*10+0, compacted
-- rows use id*10+1. This lets a single FTS row resolve unambiguously.
CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    content,
    source UNINDEXED,
    kind UNINDEXED,
    tokenize = 'unicode61 remove_diacritics 2'
);
"""

# Triggers for FTS5 sync.
# We use a synthetic rowid = original_id * 10 + source_tag so the FTS table
# can index both tables in one place without rowid collisions.
_TRIGGERS = """
-- NB: memory_fts is a *non-external-content* FTS5 table, so we manage its
-- contents with plain INSERT/DELETE rather than the 'delete' sentinel form.
-- The 'delete' sentinel is only valid for external-content FTS5 tables
-- (SQLite docs §4.4.2). Using it on a standalone FTS5 table raises
-- "SQL logic error".
CREATE TRIGGER IF NOT EXISTS raw_memory_ai AFTER INSERT ON raw_memory BEGIN
    INSERT INTO memory_fts(rowid, content, source, kind)
    VALUES (new.id * 10 + 0, new.content, 'raw', new.kind);
END;

CREATE TRIGGER IF NOT EXISTS raw_memory_ad AFTER DELETE ON raw_memory BEGIN
    DELETE FROM memory_fts WHERE rowid = old.id * 10 + 0;
END;

CREATE TRIGGER IF NOT EXISTS raw_memory_au AFTER UPDATE ON raw_memory BEGIN
    DELETE FROM memory_fts WHERE rowid = old.id * 10 + 0;
    INSERT INTO memory_fts(rowid, content, source, kind)
    VALUES (new.id * 10 + 0, new.content, 'raw', new.kind);
END;

CREATE TRIGGER IF NOT EXISTS compacted_ai AFTER INSERT ON compacted_memory BEGIN
    INSERT INTO memory_fts(rowid, content, source, kind)
    VALUES (new.id * 10 + 1, new.summary, 'compacted', 'compacted');
END;

CREATE TRIGGER IF NOT EXISTS compacted_ad AFTER DELETE ON compacted_memory BEGIN
    DELETE FROM memory_fts WHERE rowid = old.id * 10 + 1;
END;
"""


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------
@dataclass
class MemoryRow:
    id: int
    kind: str
    content: str
    meta: Dict[str, Any]
    ts: float
    source: str  # 'raw' | 'compacted'
    score: Optional[float] = None  # only populated by search()

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        if self.score is None:
            d.pop("score", None)
        return d


@dataclass
class Stats:
    raw_count: int
    raw_uncompacted: int
    compacted_count: int
    db_size_bytes: int
    schema_version: int
    last_compaction: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# FTS5 query sanitization
# ---------------------------------------------------------------------------
_FTS_SAFE_RE = re.compile(r"[A-Za-z0-9_']+")


def sanitize_fts_query(q: str, *, mode: str = "or") -> str:
    """Turn an arbitrary user string into a safe FTS5 MATCH expression.

    Adapted from Hermes ``tools/session_search_tool.py`` sanitize helper:
    strips operator characters, wraps hyphenated terms in quotes, drops
    dangling booleans. We default to ``OR`` between terms because FTS5's
    implicit ``AND`` is too strict for recall-oriented memory search
    (cf. ``session_search_tool.py:521`` tool-description guidance).

    mode="or"  → tokens joined by OR (recall-biased, default)
    mode="and" → tokens joined by implicit AND (precision-biased)
    """
    if not q or not q.strip():
        return ""
    # Allow already-quoted phrases to pass through unmolested.
    phrases = []
    def _capture(m: re.Match) -> str:
        phrases.append(m.group(0))
        return f" __PH{len(phrases)-1}__ "

    tmp = re.sub(r'"[^"]+"', _capture, q)
    # Extract bare tokens
    tokens = _FTS_SAFE_RE.findall(tmp)
    # Restore phrases
    restored: List[str] = []
    for t in tokens:
        m = re.fullmatch(r"__PH(\d+)__", t)
        if m:
            restored.append(phrases[int(m.group(1))])
        elif t:
            restored.append(t)
    if not restored:
        return ""
    joiner = " OR " if mode == "or" else " "
    return joiner.join(restored)


# ---------------------------------------------------------------------------
# Dedup key
# ---------------------------------------------------------------------------
def _dedup_key(kind: str, content: str) -> str:
    """Stable dedup key: normalize whitespace + lowercase + hash."""
    import hashlib
    norm = re.sub(r"\s+", " ", content.strip().lower())
    return hashlib.sha256(f"{kind}::{norm}".encode("utf-8")).hexdigest()[:32]


# ---------------------------------------------------------------------------
# File-lock helper (fcntl.flock on a sidecar .lock file)
# ---------------------------------------------------------------------------
@contextlib.contextmanager
def _write_lock(db_path: Path) -> Iterator[None]:
    """Coarse cross-process write lock.

    Replicates the pattern from Hermes ``memory_tool.py:142-177``: a separate
    ``.lock`` file so the DB itself can be renamed/compacted underneath.
    fcntl.flock is advisory but cooperative across all our own entry points.
    """
    if fcntl is None:
        yield
        return
    lock_path = db_path.with_suffix(db_path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fh, fcntl.LOCK_UN)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# MemoryStore
# ---------------------------------------------------------------------------
class MemoryStore:
    """SQLite+FTS5 memory store.

    Thread-unsafe by design: each process/thread should create its own
    ``MemoryStore`` instance. SQLite WAL + BEGIN IMMEDIATE handles inter-
    connection concurrency; ``_write_lock`` adds cross-process serialization
    for logically atomic multi-statement operations (e.g. compaction).
    """

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: Optional[sqlite3.Connection] = None
        self._init_schema()

    # -- connection --
    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(
                self.db_path,
                timeout=1.0,
                isolation_level=None,  # autocommit; we manage transactions manually
            )
            self._conn.row_factory = sqlite3.Row
            # Apply pragmas per-connection
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "MemoryStore":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    # -- schema --
    def _init_schema(self) -> None:
        c = self.conn
        # Execute DDL + triggers; safe to re-run (all IF NOT EXISTS).
        c.executescript(_DDL)
        c.executescript(_TRIGGERS)
        cur = c.execute("SELECT version FROM schema_version LIMIT 1")
        row = cur.fetchone()
        if row is None:
            c.execute("INSERT INTO schema_version(version) VALUES (?)", (SCHEMA_VERSION,))

    # -- append --
    def append(
        self,
        kind: str,
        content: str,
        *,
        meta: Optional[Dict[str, Any]] = None,
        ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Insert a new raw_memory row. Returns {id, deduped}.

        If an identical (kind,content) already exists (normalized hash match),
        the existing row's id is returned with ``deduped=True`` and no insert
        is performed. This mirrors Hermes ``memory_tool.add()`` behaviour
        (see memory_tool.py:241-243).
        """
        if kind not in VALID_KINDS:
            raise ValueError(f"invalid kind {kind!r}; expected one of {sorted(VALID_KINDS)}")
        content = (content or "").strip()
        if not content:
            raise ValueError("content cannot be empty")
        if meta is None:
            meta = {}
        meta_json = json.dumps(meta, ensure_ascii=False, sort_keys=True)
        ts = ts if ts is not None else time.time()
        key = _dedup_key(kind, content)

        with _write_lock(self.db_path):
            c = self.conn
            c.execute("BEGIN IMMEDIATE")
            try:
                cur = c.execute(
                    "SELECT id FROM raw_memory WHERE dedup_key=?", (key,)
                )
                existing = cur.fetchone()
                if existing is not None:
                    c.execute("COMMIT")
                    return {"id": existing["id"], "deduped": True}
                cur = c.execute(
                    "INSERT INTO raw_memory(kind, content, meta, ts, dedup_key) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (kind, content, meta_json, ts, key),
                )
                new_id = cur.lastrowid
                c.execute("COMMIT")
                return {"id": int(new_id), "deduped": False}
            except Exception:
                c.execute("ROLLBACK")
                raise

    # -- upsert by source_file --
    def upsert_by_source(
        self,
        kind: str,
        content: str,
        source_file: str,
        *,
        meta: Optional[Dict[str, Any]] = None,
        ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Replace any existing rows whose meta.source_file matches, then insert.

        Used by the md→SQLite mirror hook: when an md memory file is edited,
        the prior row(s) originating from that file are removed and the new
        content inserted — keeping SQLite 1:1 with the md filesystem for
        md-backed memories. Non-md memories (no source_file) should continue
        using ``append``.

        Returns ``{"id": new_id, "replaced": N}`` where N is the count of
        rows deleted prior to insert.
        """
        if kind not in VALID_KINDS:
            raise ValueError(f"invalid kind {kind!r}; expected one of {sorted(VALID_KINDS)}")
        content = (content or "").strip()
        if not content:
            raise ValueError("content cannot be empty")
        if not source_file:
            raise ValueError("source_file required for upsert_by_source")
        if meta is None:
            meta = {}
        meta = dict(meta)
        meta.setdefault("source_file", source_file)
        meta_json = json.dumps(meta, ensure_ascii=False, sort_keys=True)
        ts = ts if ts is not None else time.time()
        key = _dedup_key(kind, content)

        with _write_lock(self.db_path):
            c = self.conn
            c.execute("BEGIN IMMEDIATE")
            try:
                cur = c.execute(
                    "DELETE FROM raw_memory "
                    "WHERE json_extract(meta, '$.source_file') = ?",
                    (source_file,),
                )
                replaced = cur.rowcount
                cur = c.execute(
                    "INSERT INTO raw_memory(kind, content, meta, ts, dedup_key) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (kind, content, meta_json, ts, key),
                )
                new_id = cur.lastrowid
                c.execute("COMMIT")
                return {"id": int(new_id), "replaced": int(replaced)}
            except Exception:
                c.execute("ROLLBACK")
                raise

    # -- search --
    def search(
        self,
        query: str,
        *,
        k: int = 5,
        kinds: Optional[Sequence[str]] = None,
        recency_half_life_days: float = 30.0,
    ) -> List[MemoryRow]:
        """FTS5 MATCH + BM25 ranking + mild recency bias.

        Scoring: ``final = bm25 + recency_bonus`` where lower bm25 is better
        (SQLite convention). We subtract a small exponential-decay bonus from
        bm25 so fresher rows rise. See SPEC.md §Retrieval Algorithm for the
        formula derivation.

        Deduplication: if a compacted row's source_ids contains a raw_memory
        id that also hit, we drop the raw hit. This prevents the same fact
        appearing twice in results.
        """
        q = sanitize_fts_query(query, mode="or")
        if not q:
            return []
        kinds_set = set(kinds) if kinds else None
        now = time.time()
        # Fetch extra rows so we have room for post-filtering and dedup.
        fetch = max(k * 4, 20)

        sql = (
            "SELECT rowid, bm25(memory_fts) AS score, content, source, kind "
            "FROM memory_fts WHERE memory_fts MATCH ? "
            "ORDER BY bm25(memory_fts) ASC LIMIT ?"
        )
        rows = self.conn.execute(sql, (q, fetch)).fetchall()

        # Resolve back to full records + apply recency bias.
        resolved: List[Tuple[float, MemoryRow]] = []
        compacted_source_ids: set[int] = set()
        for r in rows:
            rowid = int(r["rowid"])
            source_tag = rowid % 10
            real_id = rowid // 10
            source = "raw" if source_tag == 0 else "compacted"
            if source == "raw":
                full = self.conn.execute(
                    "SELECT id, kind, content, meta, ts FROM raw_memory WHERE id=?",
                    (real_id,),
                ).fetchone()
                if full is None:
                    continue
                if kinds_set is not None and full["kind"] not in kinds_set:
                    continue
                age_days = max(0.0, (now - float(full["ts"])) / 86400.0)
                recency = 2.0 ** (-age_days / max(recency_half_life_days, 0.1))
                final = float(r["score"]) - recency  # lower = better
                resolved.append((
                    final,
                    MemoryRow(
                        id=int(full["id"]),
                        kind=str(full["kind"]),
                        content=str(full["content"]),
                        meta=json.loads(full["meta"] or "{}"),
                        ts=float(full["ts"]),
                        source="raw",
                        score=final,
                    ),
                ))
            else:
                full = self.conn.execute(
                    "SELECT id, summary, source_ids, ts FROM compacted_memory WHERE id=?",
                    (real_id,),
                ).fetchone()
                if full is None:
                    continue
                try:
                    sids = json.loads(full["source_ids"] or "[]")
                except (TypeError, ValueError):
                    sids = []
                compacted_source_ids.update(int(x) for x in sids if isinstance(x, (int, str)))
                age_days = max(0.0, (now - float(full["ts"])) / 86400.0)
                recency = 2.0 ** (-age_days / max(recency_half_life_days, 0.1))
                final = float(r["score"]) - recency - 0.1  # slight preference for summaries
                resolved.append((
                    final,
                    MemoryRow(
                        id=int(full["id"]),
                        kind=COMPACTED_KIND,
                        content=str(full["summary"]),
                        meta={"source_ids": sids},
                        ts=float(full["ts"]),
                        source="compacted",
                        score=final,
                    ),
                ))

        # Drop raw rows whose id is already covered by a compacted row in the
        # same result set — avoids double-counting.
        deduped: List[MemoryRow] = []
        seen_raw: set[int] = set()
        for _, row in sorted(resolved, key=lambda pair: pair[0]):
            if row.source == "raw":
                if row.id in compacted_source_ids:
                    continue
                if row.id in seen_raw:
                    continue
                seen_raw.add(row.id)
            deduped.append(row)
            if len(deduped) >= k:
                break
        return deduped

    # -- recent --
    def recent(self, kind: Optional[str] = None, *, limit: int = 10) -> List[MemoryRow]:
        if kind is not None and kind not in VALID_KINDS and kind != COMPACTED_KIND:
            raise ValueError(f"invalid kind {kind!r}")
        if kind == COMPACTED_KIND:
            # `id DESC` tiebreak guarantees byte-deterministic selection when
            # multiple rows share a `ts` (see bootloader.py determinism
            # invariant; SQLite ordering of rowid ties is otherwise
            # implementation-defined).
            sql = (
                "SELECT id, summary AS content, source_ids, ts FROM compacted_memory "
                "ORDER BY ts DESC, id DESC LIMIT ?"
            )
            rows = self.conn.execute(sql, (limit,)).fetchall()
            out: List[MemoryRow] = []
            for r in rows:
                try:
                    sids = json.loads(r["source_ids"] or "[]")
                except (TypeError, ValueError):
                    sids = []
                out.append(MemoryRow(
                    id=int(r["id"]),
                    kind=COMPACTED_KIND,
                    content=str(r["content"]),
                    meta={"source_ids": sids},
                    ts=float(r["ts"]),
                    source="compacted",
                ))
            return out
        if kind is None:
            # `id DESC` tiebreak: byte-determinism invariant (bootloader.py).
            sql = (
                "SELECT id, kind, content, meta, ts FROM raw_memory "
                "ORDER BY ts DESC, id DESC LIMIT ?"
            )
            rows = self.conn.execute(sql, (limit,)).fetchall()
        else:
            sql = (
                "SELECT id, kind, content, meta, ts FROM raw_memory WHERE kind=? "
                "ORDER BY ts DESC, id DESC LIMIT ?"
            )
            rows = self.conn.execute(sql, (kind, limit)).fetchall()
        return [
            MemoryRow(
                id=int(r["id"]),
                kind=str(r["kind"]),
                content=str(r["content"]),
                meta=json.loads(r["meta"] or "{}"),
                ts=float(r["ts"]),
                source="raw",
            )
            for r in rows
        ]

    # -- stats --
    def stats(self) -> Stats:
        raw_count = self.conn.execute("SELECT COUNT(*) FROM raw_memory").fetchone()[0]
        raw_uncomp = self.conn.execute(
            "SELECT COUNT(*) FROM raw_memory WHERE compacted=0"
        ).fetchone()[0]
        comp_count = self.conn.execute("SELECT COUNT(*) FROM compacted_memory").fetchone()[0]
        try:
            size = self.db_path.stat().st_size
        except OSError:
            size = 0
        version = self.conn.execute("SELECT version FROM schema_version").fetchone()[0]
        last_run_row = self.conn.execute(
            "SELECT id, started_at, ended_at, status, chunks, produced, notes "
            "FROM compaction_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        last_run = None
        if last_run_row is not None:
            last_run = {k: last_run_row[k] for k in last_run_row.keys()}
        return Stats(
            raw_count=int(raw_count),
            raw_uncompacted=int(raw_uncomp),
            compacted_count=int(comp_count),
            db_size_bytes=int(size),
            schema_version=int(version),
            last_compaction=last_run,
        )

    # -- compaction support --
    def fetch_uncompacted(self, *, limit: int = 200, kind: Optional[str] = None) -> List[MemoryRow]:
        """Return oldest-first uncompacted rows suitable for a compaction run."""
        if kind is None:
            sql = (
                "SELECT id, kind, content, meta, ts FROM raw_memory "
                "WHERE compacted=0 ORDER BY ts ASC LIMIT ?"
            )
            rows = self.conn.execute(sql, (limit,)).fetchall()
        else:
            sql = (
                "SELECT id, kind, content, meta, ts FROM raw_memory "
                "WHERE compacted=0 AND kind=? ORDER BY ts ASC LIMIT ?"
            )
            rows = self.conn.execute(sql, (kind, limit)).fetchall()
        return [
            MemoryRow(
                id=int(r["id"]),
                kind=str(r["kind"]),
                content=str(r["content"]),
                meta=json.loads(r["meta"] or "{}"),
                ts=float(r["ts"]),
                source="raw",
            )
            for r in rows
        ]

    def record_compaction_run_start(self) -> int:
        with _write_lock(self.db_path):
            cur = self.conn.execute(
                "INSERT INTO compaction_runs(started_at, status) VALUES (?, 'running')",
                (time.time(),),
            )
            return int(cur.lastrowid)

    def record_compaction_run_end(
        self,
        run_id: int,
        *,
        status: str,
        chunks: int,
        produced: int,
        notes: Optional[str] = None,
    ) -> None:
        with _write_lock(self.db_path):
            self.conn.execute(
                "UPDATE compaction_runs SET ended_at=?, status=?, chunks=?, produced=?, notes=? "
                "WHERE id=?",
                (time.time(), status, chunks, produced, notes, run_id),
            )

    def insert_compacted(
        self,
        *,
        summary: str,
        source_ids: Sequence[int],
        model: str = "claude-cli",
        ts: Optional[float] = None,
    ) -> int:
        """Insert a compacted row and mark source raw rows as compacted=1."""
        ts = ts if ts is not None else time.time()
        ids_json = json.dumps(sorted(int(x) for x in source_ids))
        with _write_lock(self.db_path):
            c = self.conn
            c.execute("BEGIN IMMEDIATE")
            try:
                cur = c.execute(
                    "INSERT INTO compacted_memory(summary, source_ids, source_count, ts, model) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (summary.strip(), ids_json, len(source_ids), ts, model),
                )
                new_id = int(cur.lastrowid)
                if source_ids:
                    placeholders = ",".join("?" for _ in source_ids)
                    c.execute(
                        f"UPDATE raw_memory SET compacted=1 WHERE id IN ({placeholders})",
                        tuple(int(x) for x in source_ids),
                    )
                c.execute("COMMIT")
                return new_id
            except Exception:
                c.execute("ROLLBACK")
                raise
