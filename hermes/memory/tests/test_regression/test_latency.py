"""Scenario 2: 500 memories stored → search latency stays < 200 ms.

This is a soft performance regression guard. We write 500 rows, then time
a search call. The assertion has generous slack because CI runners vary,
but we still want to catch O(N^2) regressions.
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes.memory.store import MemoryStore


@pytest.mark.timeout(30)  # fall back to default if pytest-timeout missing
def test_search_latency_under_200ms(db_path: Path) -> None:
    s = MemoryStore(db_path)
    t0 = time.time()
    for i in range(500):
        s.append(
            "fact",
            f"Entry number {i}: the quick brown fox jumps over #{i} lazy dogs in Sample City",
            ts=time.time() - (i * 60),  # spread over last ~8h
        )
    ingest = time.time() - t0

    # Warm the cache (FTS5 in-memory structures)
    _ = s.search("quick brown fox", k=5)

    # Timed search
    t1 = time.perf_counter()
    hits = s.search("quick brown fox Sample City", k=5)
    elapsed = (time.perf_counter() - t1) * 1000
    assert hits, "expected FTS hit"
    # Soft bound: 200ms. Most machines land well under 20ms.
    assert elapsed < 200.0, f"search took {elapsed:.1f}ms with 500 rows; ingest was {ingest:.2f}s"
