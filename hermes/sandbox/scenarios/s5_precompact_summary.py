"""Scenario 5 — long-context PreCompact.

Ours: write a long synthetic transcript, invoke the PreCompact hook
(hermes/trace/hooks/pre_compact.py) as a subprocess with a hook-shaped
JSON input. Measure emitted bytes and exit code; check whether the
hook wrote any draft summary to HERMES_TRACE_HOME.

Original: simulate by tail-truncating the transcript to the last 200
lines — the pre-refactor "compaction" strategy had no hook, just a
crude truncation step.
"""

from __future__ import annotations

from pathlib import Path
from typing import List

from hermes.sandbox.fixtures import seeds
from hermes.sandbox.shim import ours, original


NAME = "s5_precompact_summary"
DESCRIPTION = "Long-context compaction — PreCompact hook vs tail-truncate."
N_TURNS = 400


def run(env, stack: str) -> List[dict]:
    results: List[dict] = []
    transcript = env.sandbox_home / f"transcript_{stack}.jsonl"
    seeds.write_long_transcript(transcript, n_turns=N_TURNS)

    if stack == "ours":
        r = ours.pre_compact(str(transcript))
        # check drafts dir
        drafts = list((env.trace_home / "drafts").glob("*"))
        r.detail["drafts_written"] = len(drafts)
        results.append(r.to_jsonable())
    elif stack == "original":
        r = original.pre_compact(str(transcript))
        r.detail["drafts_written"] = 0
        results.append(r.to_jsonable())
    else:
        raise ValueError(stack)
    return results
