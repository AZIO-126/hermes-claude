"""Evaluation harness: pairwise judge + axis scoring against recorded traces.

The judge is `claude --print` called via claude_cli.run_claude. We use
pairwise (A vs B) comparison with position randomization and disagreement
detection (see SPEC.md §5.2) instead of Hermes' absolute 0-1 scoring
(hermes-gepa/evolution/core/fitness.py:64-104).

Why pairwise:
- A mutation like "... and follow every instruction carefully." nudges the
  absolute-rubric judge upward on procedure_following without changing any
  real behavior. Pairwise (A vs B) makes this invisible — both sides either
  have the filler or they don't.
- Position swap catches order bias (judges prefer the first option more
  often than chance). If judge flips under swap, pair is discarded.

Pareto axes (see SPEC.md §4):
  task_success_rate — pairwise win rate on general traces
  conciseness       — min(1, orig_len / mutant_len)
  robustness        — pairwise win rate on edge-case traces
  latency_proxy     — 1 / (1 + 0.001 * mutant_len)

Axes all normalized "higher is better" at collection. See pareto.py top-of-file
for why this convention matters.
"""

from __future__ import annotations

import json
import random
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from hermes.evolution.budget import Budget, BudgetExceeded
from hermes.evolution.candidates import Candidate
from hermes.evolution.claude_cli import run_claude


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

@dataclass
class Trace:
    """One recorded task sample drawn from subagent B's trace DB."""
    task_input: str
    success: bool = True
    tags: list[str] = field(default_factory=list)
    skill_name: Optional[str] = None

    @property
    def is_edge_case(self) -> bool:
        return any(t.lower() in ("edge_case", "retry", "failure") for t in self.tags) or not self.success


@dataclass
class JudgeVerdict:
    """Outcome of a single (trace, A, B) judge call with position swap."""
    a_wins_forward: Optional[str]  # "A" | "B" | "tie" | None (parse fail)
    a_wins_swapped: Optional[str]  # "A" | "B" | "tie" | None
    flipped: bool  # True if the judge disagrees with itself under swap
    parse_failure: bool
    notes: str = ""

    @property
    def mutant_win_share(self) -> float:
        """Return mutant's share of wins in the 2 trials. Tie = 0.5.
        Mutant is B in the forward order, A in swapped (positions swapped).
        Returns 0.5 if flipped/unreliable.
        """
        if self.flipped or self.parse_failure:
            return 0.5
        def _val_forward(v):
            # forward: A=original, B=mutant → mutant wins iff B
            if v == "B": return 1.0
            if v == "A": return 0.0
            return 0.5
        def _val_swapped(v):
            # swapped: A=mutant, B=original → mutant wins iff A
            if v == "A": return 1.0
            if v == "B": return 0.0
            return 0.5
        f = _val_forward(self.a_wins_forward)
        s = _val_swapped(self.a_wins_swapped)
        return (f + s) / 2.0


@dataclass
class EvalResult:
    axes: dict[str, float] = field(default_factory=dict)
    judge_unreliable: bool = False
    pair_count: int = 0
    pair_flip_count: int = 0
    judge_parse_failures: int = 0
    notes: list[str] = field(default_factory=list)
    status: str = "ok"  # ok | insufficient_corpus | budget_exhausted | error

    def to_dict(self) -> dict:
        return {
            "axes": self.axes,
            "judge_unreliable": self.judge_unreliable,
            "pair_count": self.pair_count,
            "pair_flip_count": self.pair_flip_count,
            "judge_parse_failures": self.judge_parse_failures,
            "notes": self.notes,
            "status": self.status,
        }


# ---------------------------------------------------------------------------
# Trace sampling — reads subagent B's SQLite DB, degrades gracefully
# ---------------------------------------------------------------------------

def sample_traces(
    db_path: Path,
    skill_name: str,
    *,
    limit: int = 20,
    random_seed: Optional[int] = None,
) -> list[Trace]:
    """Read up to `limit` traces. Dispatches on schema:
      - legacy `traces` table (tests + older trace DBs)
      - production `tool_events` + `sessions` (live hermes trace layer)
    Empty on missing DB, missing tables, or no matching records.
    """
    if not db_path.exists():
        return []

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.OperationalError:
        return []

    rows: list[Trace] = []
    try:
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {r[0] for r in cur.fetchall()}
        if "traces" in tables:
            rows = _sample_legacy_traces(cur, skill_name, limit)
        elif "tool_events" in tables and "sessions" in tables:
            rows = _sample_tool_events(cur, skill_name, limit)
    finally:
        conn.close()

    if random_seed is not None:
        random.Random(random_seed).shuffle(rows)
    return rows[:limit]


def _sample_legacy_traces(cur, skill_name: str, limit: int) -> list[Trace]:
    rows: list[Trace] = []
    try:
        cur.execute(
            "SELECT task_input, success, tags, skill_name FROM traces "
            "WHERE skill_name = ? AND task_input IS NOT NULL "
            "LIMIT ?",
            (skill_name, limit * 4),
        )
    except sqlite3.OperationalError:
        cur.execute("SELECT * FROM traces LIMIT ?", (limit * 4,))
    for row in cur.fetchall():
        try:
            task = str(row[0]).strip() if row[0] else ""
            if len(task) < 20 or re.match(r"^(hi|hello|hey|ok|thanks)[.!?]*$", task, re.I):
                continue
            if _looks_like_pii(task):
                continue
            success = bool(row[1]) if len(row) > 1 else True
            tags_str = str(row[2]) if len(row) > 2 and row[2] else ""
            skill = str(row[3]) if len(row) > 3 else skill_name
            rows.append(
                Trace(
                    task_input=task,
                    success=success,
                    tags=[t.strip() for t in tags_str.split(",") if t.strip()],
                    skill_name=skill,
                )
            )
        except (IndexError, TypeError):
            continue
    return rows


def _sample_tool_events(cur, skill_name: str, limit: int) -> list[Trace]:
    """Adapter: group tool_events by session, synthesize a task_input from
    the first few tool calls' descriptions/commands/prompts, tag with
    edge_case when the session had errors."""
    try:
        cur.execute(
            "SELECT session_id, error_count FROM sessions "
            "ORDER BY last_event_at DESC LIMIT ?",
            (limit * 3,),
        )
    except sqlite3.OperationalError:
        return []
    out: list[Trace] = []
    for sid, err_count in cur.fetchall():
        try:
            cur.execute(
                "SELECT tool_name, input_preview, is_error FROM tool_events "
                "WHERE session_id = ? AND input_preview IS NOT NULL "
                "ORDER BY ts ASC LIMIT 8",
                (sid,),
            )
        except sqlite3.OperationalError:
            continue
        evs = cur.fetchall()
        parts: list[str] = []
        has_err = bool(err_count)
        for tname, preview, is_err in evs:
            if is_err:
                has_err = True
            desc = _extract_description(preview)
            if desc and len(desc) > 15:
                parts.append(f"[{tname}] {desc}")
        if not parts:
            continue
        task_input = " | ".join(parts[:4])
        if len(task_input) < 40 or _looks_like_pii(task_input):
            continue
        out.append(
            Trace(
                task_input=task_input,
                success=not has_err,
                tags=["edge_case"] if has_err else [],
                skill_name=skill_name,
            )
        )
        if len(out) >= limit:
            break
    return out


def _extract_description(preview_json) -> str:
    if not preview_json:
        return ""
    try:
        obj = json.loads(preview_json)
    except (json.JSONDecodeError, TypeError):
        return str(preview_json)[:160]
    if isinstance(obj, dict):
        for k in ("description", "prompt", "command", "query", "pattern", "content"):
            v = obj.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()[:200]
    return str(obj)[:160]


_PII_PATTERNS = [
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"),  # API key format
    re.compile(r"\b\+?\d[\d\s\-().]{9,}\b"),  # phone-ish
]


def _looks_like_pii(s: str) -> bool:
    return any(p.search(s) for p in _PII_PATTERNS)


# ---------------------------------------------------------------------------
# Judge prompt + parse
# ---------------------------------------------------------------------------

JUDGE_PROMPT_TEMPLATE = """You are a strict, impartial judge. Two AI agents (A and B) each attempted the same task. They were given different instruction files. Your job is to decide which response is better.

Return a SINGLE JSON object on one line. No other text. Example outputs:
{{"winner": "A", "reason": "A followed the procedure more precisely."}}
{{"winner": "B", "reason": "B caught an edge case A missed."}}
{{"winner": "tie", "reason": "Both responses were equivalent."}}

=== TASK ===
{task}

=== AGENT A RESPONSE ===
{response_a}

=== AGENT B RESPONSE ===
{response_b}

=== YOUR VERDICT (JSON only) ===
"""


_JSON_VERDICT_RE = re.compile(r'\{[^{}]*"winner"[^{}]*\}')


def parse_judge_verdict(raw: str) -> Optional[str]:
    """Return 'A' | 'B' | 'tie' from a judge response, or None if unparseable."""
    m = _JSON_VERDICT_RE.search(raw)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    w = str(obj.get("winner", "")).strip().lower()
    if w in ("a", "b", "tie"):
        return {"a": "A", "b": "B", "tie": "tie"}[w]
    return None


SIMULATE_PROMPT_TEMPLATE = """You are an AI agent. Your instruction file is below. Follow it to respond to the user's task.

=== INSTRUCTION FILE ===
{skill_body}

=== USER TASK ===
{task}

=== YOUR RESPONSE ==="""


def simulate(
    skill: Candidate,
    task: str,
    *,
    budget: Budget,
    timeout: float = 30.0,
) -> Optional[str]:
    """Produce an agent response for (skill, task). Returns None on failure."""
    try:
        budget.check()
    except BudgetExceeded:
        return None

    prompt = SIMULATE_PROMPT_TEMPLATE.format(skill_body=skill.body, task=task)
    call = run_claude(prompt, timeout=timeout)
    budget.charge(
        prompt_len=len(prompt),
        response_len=len(call.stdout),
        seconds=call.wall_seconds,
        op="simulate",
        skill=skill.name,
    )
    if call.timed_out or call.exit_code != 0 or not call.stdout.strip():
        return None
    return call.stdout.strip()


def judge_pair(
    task: str,
    response_original: str,
    response_mutant: str,
    *,
    budget: Budget,
    timeout: float = 30.0,
) -> JudgeVerdict:
    """Run the pairwise judge twice — once forward, once with positions swapped."""
    # Forward: A = original, B = mutant
    try:
        budget.check()
    except BudgetExceeded:
        return JudgeVerdict(None, None, flipped=False, parse_failure=True, notes="budget exhausted")

    prompt_f = JUDGE_PROMPT_TEMPLATE.format(
        task=task, response_a=response_original, response_b=response_mutant
    )
    call_f = run_claude(prompt_f, timeout=timeout)
    budget.charge(
        prompt_len=len(prompt_f),
        response_len=len(call_f.stdout),
        seconds=call_f.wall_seconds,
        op="judge_forward",
    )
    verdict_f = parse_judge_verdict(call_f.stdout)

    # Swapped: A = mutant, B = original
    try:
        budget.check()
    except BudgetExceeded:
        return JudgeVerdict(verdict_f, None, flipped=False, parse_failure=(verdict_f is None), notes="budget exhausted before swap")

    prompt_s = JUDGE_PROMPT_TEMPLATE.format(
        task=task, response_a=response_mutant, response_b=response_original
    )
    call_s = run_claude(prompt_s, timeout=timeout)
    budget.charge(
        prompt_len=len(prompt_s),
        response_len=len(call_s.stdout),
        seconds=call_s.wall_seconds,
        op="judge_swapped",
    )
    verdict_s = parse_judge_verdict(call_s.stdout)

    parse_failure = verdict_f is None or verdict_s is None
    # Flipped iff judge reverses under swap (choosing same literal label twice).
    # Forward A = original; swapped A = mutant. If judge said A both times, that
    # means it switched sides. Similarly B both times.
    flipped = False
    if verdict_f and verdict_s and verdict_f != "tie" and verdict_s != "tie":
        if verdict_f == verdict_s:
            flipped = True

    return JudgeVerdict(
        a_wins_forward=verdict_f,
        a_wins_swapped=verdict_s,
        flipped=flipped,
        parse_failure=parse_failure,
    )


# ---------------------------------------------------------------------------
# Top-level evaluate()
# ---------------------------------------------------------------------------

_MIN_CORPUS = 3
_UNRELIABLE_FLIP_RATIO = 0.4


def evaluate(
    original: Candidate,
    mutant: Candidate,
    *,
    traces: list[Trace],
    budget: Budget,
    timeout_per_call: float = 30.0,
) -> EvalResult:
    """Score (original vs mutant) on four axes via pairwise judge over traces.

    Returns an EvalResult. Never raises — budget exhaustion is reflected in
    status/notes.
    """
    res = EvalResult()

    # conciseness + latency_proxy: computed without any LLM calls.
    orig_len = max(1, len(original.body))
    mut_len = max(1, len(mutant.body))
    res.axes["conciseness"] = min(1.0, orig_len / mut_len)
    # invert_minimize semantics: longer = lower score, saturates near 1 for short bodies.
    res.axes["latency_proxy"] = 1000.0 / (1000.0 + mut_len)

    if len(traces) < _MIN_CORPUS:
        res.status = "insufficient_corpus"
        res.notes.append(f"only {len(traces)} traces available; need >= {_MIN_CORPUS}")
        # Set judge axes to 0.5 (tie) so the mutant neither dominates nor is
        # dominated on these axes.
        res.axes["task_success_rate"] = 0.5
        res.axes["robustness"] = 0.5
        return res

    # Split traces into general vs edge-case buckets.
    edge_traces = [t for t in traces if t.is_edge_case]
    general_traces = [t for t in traces if not t.is_edge_case]

    # If one bucket is empty, fall back to the other for that axis.
    def _run(bucket: list[Trace]) -> tuple[Optional[float], int, int, int]:
        """Returns (win_rate_or_None, pair_count, flip_count, parse_fail_count)."""
        if not bucket:
            return None, 0, 0, 0
        wins: list[float] = []
        flip_count = 0
        parse_fails = 0
        for tr in bucket:
            try:
                budget.check()
            except BudgetExceeded:
                res.notes.append("budget exhausted mid-evaluation")
                res.status = "budget_exhausted"
                break
            resp_o = simulate(original, tr.task_input, budget=budget, timeout=timeout_per_call)
            resp_m = simulate(mutant, tr.task_input, budget=budget, timeout=timeout_per_call)
            if resp_o is None or resp_m is None:
                # Simulation failed for this trace. Count as tie.
                wins.append(0.5)
                continue
            verdict = judge_pair(
                tr.task_input, resp_o, resp_m, budget=budget, timeout=timeout_per_call
            )
            if verdict.flipped:
                flip_count += 1
            if verdict.parse_failure:
                parse_fails += 1
            wins.append(verdict.mutant_win_share)
        if not wins:
            return None, 0, flip_count, parse_fails
        return (sum(wins) / len(wins)), len(wins), flip_count, parse_fails

    # Robustness from edge bucket (falls back to general when empty).
    gen_win, gen_n, gen_flip, gen_parsefail = _run(general_traces or traces)
    edge_win, edge_n, edge_flip, edge_parsefail = _run(edge_traces or general_traces or traces)

    res.axes["task_success_rate"] = gen_win if gen_win is not None else 0.5
    res.axes["robustness"] = edge_win if edge_win is not None else 0.5

    res.pair_count = gen_n + edge_n
    res.pair_flip_count = gen_flip + edge_flip
    res.judge_parse_failures = gen_parsefail + edge_parsefail

    if res.pair_count > 0 and (res.pair_flip_count / res.pair_count) > _UNRELIABLE_FLIP_RATIO:
        res.judge_unreliable = True
        res.notes.append(
            f"judge flipped under position swap on "
            f"{res.pair_flip_count}/{res.pair_count} pairs (>{_UNRELIABLE_FLIP_RATIO:.0%})"
        )

    return res
