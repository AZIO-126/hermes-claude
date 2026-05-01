"""Scenario 1 — memory hit rate on a factual question.

Setup: seed both stacks with the SAME 10 semantic facts (kind-tagged for
ours, flat-lines for original). Then ask the same factual question whose
answer is embedded in the seed.

What we measure:
- memory_hits: how many rows the stack's retrieval surfaced
- wall_ms: plumbing + mock claude call
- stdout_bytes: bytes emitted by the mock
- exit_code: subprocess health

Ours uses FTS5 BM25 + recency bias. Original uses naive substring match
with tokenization. Both invoke the same mock, so response bytes/latency
differ only in per-stack overhead. On the current seeded fixtures both
stacks surface the same number of rows; we report the count as-is and
do NOT claim qualitative retrieval superiority here — quality requires
a human-rated eval that this harness does not run.
"""

from __future__ import annotations

from typing import List

from hermes.sandbox.fixtures import seeds
from hermes.sandbox.shim import ours, original


NAME = "s1_memory_hit"
DESCRIPTION = "Factual question that should match seeded memory."
PROMPT = "Where does the user live and what is their timezone?"


def run(env, stack: str) -> List[dict]:
    results: List[dict] = []
    if stack == "ours":
        seeds.seed_memory_ours(env.mem_db)
        r = ours.answer_question(PROMPT, session_id="s1-ours")
        results.append(r.to_jsonable())
    elif stack == "original":
        seeds.seed_memory_original(env.orig_home)
        r = original.answer_question(PROMPT, session_id="s1-orig")
        results.append(r.to_jsonable())
    else:
        raise ValueError(f"unknown stack: {stack}")
    return results
