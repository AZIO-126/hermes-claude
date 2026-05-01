"""Tests for hermes.memory.store."""
from __future__ import annotations

import json
import multiprocessing as mp
import sqlite3
import time
from pathlib import Path

import pytest

from hermes.memory import store as store_mod
from hermes.memory.store import MemoryStore, VALID_KINDS, sanitize_fts_query


# --------------------------------------------------------------------------- #
# Schema / DDL
# --------------------------------------------------------------------------- #
def test_schema_creates_expected_objects(db_path: Path) -> None:
    s = MemoryStore(db_path)
    names = {
        row["name"]
        for row in s.conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','trigger','index')"
        )
    }
    for expected in (
        "raw_memory",
        "compacted_memory",
        "memory_fts",
        "schema_version",
        "compaction_runs",
        "raw_memory_ai",
        "raw_memory_ad",
        "raw_memory_au",
        "compacted_ai",
        "compacted_ad",
        "idx_raw_memory_kind_ts",
        "idx_raw_memory_dedup",
    ):
        assert expected in names, f"missing {expected}; have {sorted(names)}"


def test_schema_idempotent(db_path: Path) -> None:
    MemoryStore(db_path).close()
    MemoryStore(db_path).close()  # re-open must not error


# --------------------------------------------------------------------------- #
# Append / dedup
# --------------------------------------------------------------------------- #
def test_append_basic(db_path: Path) -> None:
    s = MemoryStore(db_path)
    res = s.append("fact", "The sky is blue", meta={"src": "test"})
    assert res["deduped"] is False and res["id"] > 0


def test_append_rejects_unknown_kind(db_path: Path) -> None:
    s = MemoryStore(db_path)
    with pytest.raises(ValueError):
        s.append("gossip", "some content")


def test_append_rejects_empty(db_path: Path) -> None:
    s = MemoryStore(db_path)
    with pytest.raises(ValueError):
        s.append("fact", "   ")


def test_append_dedup_normalizes_whitespace_and_case(db_path: Path) -> None:
    s = MemoryStore(db_path)
    a = s.append("fact", "Hello  World")
    b = s.append("fact", "hello world")
    assert a["id"] == b["id"]
    assert b["deduped"] is True


def test_append_distinct_kinds_do_not_dedup(db_path: Path) -> None:
    s = MemoryStore(db_path)
    a = s.append("fact", "same text")
    b = s.append("preference", "same text")
    assert a["id"] != b["id"]


# --------------------------------------------------------------------------- #
# Sanitize FTS query
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "raw,expected_contains",
    [
        ("hello world", "hello OR world"),
        ("   ", ""),
        ("python-dev", "python OR dev"),
        ('"exact phrase"', '"exact phrase"'),
        ("foo AND bar", "foo OR AND OR bar"),  # AND is not special; treated as term
    ],
)
def test_sanitize_fts_query(raw: str, expected_contains: str) -> None:
    out = sanitize_fts_query(raw, mode="or")
    if expected_contains:
        assert expected_contains in out, (raw, out)
    else:
        assert out == ""


# --------------------------------------------------------------------------- #
# FTS5 search
# --------------------------------------------------------------------------- #
def test_search_returns_fts_match(db_path: Path) -> None:
    s = MemoryStore(db_path)
    s.append("fact", "User prefers Python async/await style")
    s.append("fact", "User drives a red Tesla Model 3")
    s.append("fact", "The quick brown fox jumped over lazy dogs")

    hits = s.search("python async", k=3)
    assert hits, "expected at least one hit"
    assert any("Python" in h.content for h in hits)


def test_search_respects_k(db_path: Path) -> None:
    s = MemoryStore(db_path)
    for i in range(20):
        s.append("fact", f"Apple banana fact number {i}")
    hits = s.search("apple banana", k=5)
    assert len(hits) <= 5


def test_search_kind_filter(db_path: Path) -> None:
    s = MemoryStore(db_path)
    s.append("fact", "Python is a language")
    s.append("preference", "Python is nice to use")
    hits = s.search("Python", k=10, kinds=["preference"])
    assert hits and all(h.kind == "preference" for h in hits)


def test_search_recency_bias(db_path: Path) -> None:
    s = MemoryStore(db_path)
    # Old hit: timestamp = now - 60 days
    old = s.append("fact", "Kubernetes deployment pattern A", ts=time.time() - 60 * 86400)
    # Fresh hit
    fresh = s.append("fact", "Kubernetes deployment pattern B", ts=time.time())
    hits = s.search("Kubernetes deployment", k=2)
    assert hits, "expected hits"
    # Fresh should rank first under recency bias
    assert hits[0].id == fresh["id"], [h.id for h in hits]


def test_search_empty_query_returns_empty(db_path: Path) -> None:
    s = MemoryStore(db_path)
    s.append("fact", "anything")
    assert s.search("", k=5) == []
    assert s.search("   ", k=5) == []


def test_search_compacted_dedups_raw(db_path: Path) -> None:
    s = MemoryStore(db_path)
    raw_id = s.append("fact", "Redis pub/sub handles 10k msgs/s")["id"]
    # Pretend we compacted it
    comp_id = s.insert_compacted(
        summary="Redis pub/sub can handle 10k messages per second",
        source_ids=[raw_id],
    )
    hits = s.search("Redis pub sub", k=5)
    # Compacted wins; raw is filtered out
    assert any(h.source == "compacted" and h.id == comp_id for h in hits)
    assert not any(h.source == "raw" and h.id == raw_id for h in hits)


# --------------------------------------------------------------------------- #
# Recent
# --------------------------------------------------------------------------- #
def test_recent_ordering(db_path: Path) -> None:
    s = MemoryStore(db_path)
    t0 = time.time() - 100
    ids = [s.append("fact", f"entry {i}", ts=t0 + i)["id"] for i in range(5)]
    rec = s.recent(limit=3)
    assert [r.id for r in rec] == list(reversed(ids))[:3]


def test_recent_kind_filter(db_path: Path) -> None:
    s = MemoryStore(db_path)
    s.append("fact", "fact A")
    s.append("preference", "pref A")
    s.append("preference", "pref B")
    rec = s.recent(kind="preference", limit=5)
    assert len(rec) == 2 and all(r.kind == "preference" for r in rec)


def test_recent_kind_compacted(db_path: Path) -> None:
    s = MemoryStore(db_path)
    a = s.append("fact", "raw A")["id"]
    s.insert_compacted(summary="summary one", source_ids=[a])
    rec = s.recent(kind="compacted", limit=5)
    assert len(rec) == 1 and rec[0].kind == "compacted"


# --------------------------------------------------------------------------- #
# Stats
# --------------------------------------------------------------------------- #
def test_stats_counts(db_path: Path) -> None:
    s = MemoryStore(db_path)
    for i in range(3):
        s.append("fact", f"x{i}")
    ids = [s.append("preference", f"p{i}")["id"] for i in range(2)]
    s.insert_compacted(summary="sum", source_ids=ids)
    st = s.stats().to_dict()
    assert st["raw_count"] == 5
    assert st["raw_uncompacted"] == 3  # only the facts
    assert st["compacted_count"] == 1
    assert st["schema_version"] == 1


# --------------------------------------------------------------------------- #
# Concurrent-write lock
# --------------------------------------------------------------------------- #
def _writer(db_path: str, kind: str, n: int) -> int:
    from hermes.memory.store import MemoryStore as MS
    s = MS(db_path)
    count = 0
    for i in range(n):
        s.append(kind, f"{kind}-content-{i}-{time.time_ns()}")
        count += 1
    s.close()
    return count


def test_concurrent_writes_no_corruption(db_path: Path) -> None:
    # Pre-create the DB so the file exists before workers race on it.
    MemoryStore(db_path).close()

    with mp.get_context("spawn").Pool(4) as pool:
        results = pool.starmap(
            _writer,
            [(str(db_path), "fact", 15), (str(db_path), "preference", 15),
             (str(db_path), "episodic", 15), (str(db_path), "skill_note", 15)],
        )
    assert sum(results) == 60
    s = MemoryStore(db_path)
    assert s.stats().raw_count == 60
    # FTS index should be coherent
    hits = s.search("content", k=5)
    assert hits
