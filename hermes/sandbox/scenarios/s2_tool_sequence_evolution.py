"""Scenario 2 — 6-tool sequence triggers evolution daemon proposal.

Setup (ours):
- Create a trace DB with the LEGACY `traces` schema (what evolution.eval
  expects per INTEGRATION_NOTES C.3). Seed 5 traces per sample skill.
- Also write the 3 sample skill files under a sandbox commands/ dir.
- Append 6 real tool events to the new-schema trace DB (proves the hook
  layer can record a non-trivial sequence).
- Invoke ``hermes.evolution.daemon.run`` once against the legacy trace DB.

Setup (original):
- Write 6 tool-use lines to tool_use.log (best-effort append).
- Evolution daemon is not implemented in the original stack; the shim
  returns a no_support result.

Measured: trace rows written, proposals emitted, wall-clock per stack.
"""

from __future__ import annotations

from pathlib import Path
from typing import List

from hermes.sandbox.fixtures import seeds
from hermes.sandbox.shim import ours, original


NAME = "s2_tool_sequence_evolution"
DESCRIPTION = "6 tool calls + evolution-daemon end-to-end."
TOOL_SEQUENCE = ["Read", "Grep", "Read", "Edit", "Bash", "Write"]


def run(env, stack: str) -> List[dict]:
    results: List[dict] = []

    if stack == "ours":
        # 1. Record the live 6-tool sequence into the new trace DB.
        r1 = ours.record_tool_sequence("s2-ours", TOOL_SEQUENCE)
        results.append(r1.to_jsonable())

        # 2. Seed legacy-schema trace DB + skill files for the daemon.
        legacy_db = env.sandbox_home / "legacy_traces.db"
        skills_dir = env.sandbox_home / "commands"
        seeds.seed_skills_ours(skills_dir)
        seeds.seed_legacy_traces_db(
            legacy_db, skill_names=list(seeds.SAMPLE_SKILLS.keys()), n_per=5
        )

        proposals_root = env.sandbox_home / "proposals"
        proposals_root.mkdir(parents=True, exist_ok=True)

        r2 = ours.run_evolution_once(
            skills_roots=[skills_dir],
            commands_roots=[skills_dir],
            trace_db=legacy_db,
            proposals_root=proposals_root,
            max_skills=3,
            timeout_per_call=8.0,
        )
        results.append(r2.to_jsonable())

    elif stack == "original":
        r1 = original.record_tool_sequence("s2-orig", TOOL_SEQUENCE)
        results.append(r1.to_jsonable())
        r2 = original.run_evolution_once()
        results.append(r2.to_jsonable())

    else:
        raise ValueError(f"unknown stack: {stack}")
    return results
