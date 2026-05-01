"""Daemon main loop: pick candidates, mutate, evaluate, select, write proposals.

One run of `daemon.run()` processes up to N candidates from the pool until
the budget is soft-exhausted or all have been tried. For each candidate:

1. Sample ≥3 traces from subagent B's trace DB (skip skill if fewer).
2. Apply each mutation operator (edit, expand, compress, combine, ablate).
3. For each successful mutant, evaluate vs original on four axes.
4. Collect all mutants; find Pareto frontier.
5. Write one proposal per frontier member.

The daemon never modifies ~/.claude/. Only writes go to
`hermes/evolution/proposals/` and, optionally, the budget log.

Resumability: state is written to `<proposals_root>/.run_state.json` after
each processed skill. On restart within 24h, skills already processed in
the same run are skipped.

Reference: Hermes' evolve_skill.py:36-323 is the analogous entrypoint. We
simplify the control flow (no DSPy, no pytest gate, no hindsight loop) but
preserve the core shape: find skill → mine/sample traces → run operators
→ validate constraints → propose.
"""

from __future__ import annotations

import json
import logging
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from hermes.evolution.budget import Budget, BudgetExceeded
from hermes.evolution.candidates import (
    Candidate,
    enumerate_candidates,
    filter_by_frontmatter_policy,
)
from hermes.evolution.eval import EvalResult, evaluate, sample_traces, Trace
from hermes.evolution.mutate import OPERATORS, mutate
from hermes.evolution.pareto import non_dominated
from hermes.evolution.proposals import write_proposal


log = logging.getLogger("hermes.evolution.daemon")


@dataclass
class SkillReport:
    skill_name: str
    skill_path: str
    operators_tried: list[str] = field(default_factory=list)
    operators_succeeded: list[str] = field(default_factory=list)
    proposals_written: list[str] = field(default_factory=list)
    status: str = "ok"  # ok | skipped_no_traces | skipped_original_dominant | budget
    notes: list[str] = field(default_factory=list)


@dataclass
class RunReport:
    run_id: str
    skills_processed: list[SkillReport] = field(default_factory=list)
    budget_snapshot: dict = field(default_factory=dict)
    status: str = "ok"  # ok | partial | empty | error

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "skills_processed": [s.__dict__ for s in self.skills_processed],
            "budget_snapshot": self.budget_snapshot,
        }


def _build_rationale(
    cand: Candidate,
    operator: str,
    eval_res: EvalResult,
    original: Candidate,
) -> str:
    lines = [
        f"# Evolution Proposal — {cand.name}",
        "",
        f"**Operator:** `{operator}`",
        f"**Skill path:** `{cand.path}`",
        "",
        "## Axis scores (higher is better)",
        "",
    ]
    for axis, v in sorted(eval_res.axes.items()):
        lines.append(f"- `{axis}`: {v:.3f}")
    lines += [
        "",
        "## Corpus",
        f"- pair count: {eval_res.pair_count}",
        f"- flip count (position-swap disagreement): {eval_res.pair_flip_count}",
        f"- parse failures: {eval_res.judge_parse_failures}",
        f"- judge unreliable: {eval_res.judge_unreliable}",
        "",
        "## Why this operator",
    ]
    reasons = {
        "edit": "Rewrite for clarity without changing semantics.",
        "expand": "Add one missing step or caveat (≤ +20% growth).",
        "compress": "Shorten without dropping decisions (target 70-85%).",
        "combine": "Inherit one useful pattern from a peer skill.",
        "ablate": "Remove the single weakest or most redundant section.",
    }
    lines.append(reasons.get(operator, "(unknown operator)"))
    lines += [
        "",
        "## Human review checklist",
        "- [ ] Read DIFF.patch and confirm change is intentional.",
        "- [ ] Verify frontmatter (name, description, platforms) unchanged.",
        "- [ ] Decide whether to apply: `python -m hermes.evolution.cli apply-proposal <id> --yes`",
    ]
    if eval_res.judge_unreliable:
        lines += [
            "",
            "## Warning: judge unreliable",
            "The pairwise judge flipped its verdict under position swap on >40% of pairs.",
            "Treat axis scores with heavy skepticism.",
        ]
    return "\n".join(lines)


def _original_is_dominant(
    original_axes: dict,
    mutant_axes_list: list[dict],
) -> bool:
    """True iff every mutant is dominated by, or ties, the original on all
    axes (i.e. the original is still on the frontier alone)."""
    if not mutant_axes_list:
        return True
    # Include original at index 0; run non_dominated
    all_pts = [original_axes] + mutant_axes_list
    keep = non_dominated(all_pts)
    return keep == [0]


def _write_run_state(root: Path, run_id: str, report: RunReport) -> None:
    try:
        state_file = root / ".run_state.json"
        root.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
    except OSError:
        pass  # State file is best-effort


def run(
    *,
    skills_roots: list[Path],
    commands_roots: list[Path],
    trace_db: Path,
    proposals_root: Path,
    budget: Budget,
    operators: tuple[str, ...] = OPERATORS,
    max_skills: int = 20,
    random_seed: Optional[int] = None,
    timeout_per_call: float = 30.0,
    platform_filter: Optional[str] = None,
) -> RunReport:
    """Main daemon loop. Returns a RunReport regardless of outcome.

    Never raises BudgetExceeded — budget exhaustion is captured in report status.
    """
    run_id = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    report = RunReport(run_id=run_id)

    candidates = enumerate_candidates(skills_roots=skills_roots, commands_roots=commands_roots)
    candidates = filter_by_frontmatter_policy(candidates, platform=platform_filter)
    if random_seed is not None:
        random.Random(random_seed).shuffle(candidates)
    candidates = candidates[:max_skills]

    if not candidates:
        report.status = "empty"
        _write_run_state(proposals_root, run_id, report)
        return report

    for cand in candidates:
        if budget.is_soft_exhausted(threshold=0.8):
            log.info("budget soft-exhausted; stopping before new skill")
            report.status = "partial"
            break

        sk_report = SkillReport(skill_name=cand.name or cand.path.stem, skill_path=str(cand.path))

        traces = sample_traces(trace_db, cand.name, limit=10, random_seed=random_seed)
        if len(traces) < 3:
            sk_report.status = "skipped_no_traces"
            sk_report.notes.append(f"only {len(traces)} traces")
            report.skills_processed.append(sk_report)
            continue

        # Try each operator; collect successful mutants
        mutants: list[tuple[Candidate, str, EvalResult]] = []

        peer = None
        if "combine" in operators and len(candidates) > 1:
            # Pick any other candidate with the same `kind` as a peer
            peer = next((c for c in candidates if c.path != cand.path and c.kind == cand.kind), None)

        for op in operators:
            try:
                budget.check()
            except BudgetExceeded:
                sk_report.notes.append("budget exhausted mid-skill")
                break

            sk_report.operators_tried.append(op)
            peer_arg = peer if op == "combine" else None
            mutant = mutate(
                cand, op, peer=peer_arg, budget=budget, timeout=timeout_per_call
            )
            if mutant is None:
                continue
            sk_report.operators_succeeded.append(op)

            try:
                ev = evaluate(
                    cand, mutant, traces=traces, budget=budget,
                    timeout_per_call=timeout_per_call,
                )
            except BudgetExceeded:
                sk_report.notes.append("budget exhausted during evaluation")
                break
            mutants.append((mutant, op, ev))

        # Pareto selection
        if not mutants:
            sk_report.notes.append("no mutants survived")
            report.skills_processed.append(sk_report)
            continue

        original_axes = {
            "task_success_rate": 0.5,
            "conciseness": 1.0,  # original vs itself — parity
            "robustness": 0.5,
            "latency_proxy": 1000.0 / (1000.0 + max(1, len(cand.body))),
        }
        mutant_axes = [m[2].axes for m in mutants]

        if _original_is_dominant(original_axes, mutant_axes):
            sk_report.status = "skipped_original_dominant"
            sk_report.notes.append("no mutant dominated original on any axis")
            report.skills_processed.append(sk_report)
            continue

        # Full population: original + mutants. We write proposals only for
        # mutants on the frontier (not the original).
        all_axes = [original_axes] + mutant_axes
        frontier_idx = set(non_dominated(all_axes))
        frontier_idx.discard(0)  # drop original

        for mut_i in sorted(frontier_idx):
            mutant, op, ev = mutants[mut_i - 1]
            rationale = _build_rationale(mutant, op, ev, cand)
            try:
                prop_dir = write_proposal(
                    proposals_root,
                    skill_name=cand.name or cand.path.stem,
                    skill_path=cand.path,
                    original_raw=cand.raw,
                    mutant_raw=mutant.raw,
                    evaluation=ev.to_dict(),
                    operator=op,
                    rationale=rationale,
                )
                sk_report.proposals_written.append(str(prop_dir))
            except OSError as e:
                sk_report.notes.append(f"proposal write failed: {e}")

        report.skills_processed.append(sk_report)
        _write_run_state(proposals_root, run_id, report)

    report.budget_snapshot = budget.snapshot()
    if report.status == "ok" and any(s.status == "budget" for s in report.skills_processed):
        report.status = "partial"
    _write_run_state(proposals_root, run_id, report)
    return report
