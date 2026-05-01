"""CLI surface for the evolution daemon.

Subcommands:
  run              — run one pass of the daemon
  list-proposals   — enumerate proposals
  apply-proposal   — copy MUTANT.md to the skill's real path (requires --yes)
  eval             — manual eval of one candidate/mutant pair (debug)
  propose          — manual proposal write (debug)

Stdlib argparse only.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from hermes.evolution.budget import Budget
from hermes.evolution.candidates import default_claude_dirs
from hermes.evolution.daemon import run as daemon_run
from hermes.evolution.proposals import apply_proposal as do_apply, list_proposals


DEFAULT_PROPOSALS_ROOT = Path(__file__).resolve().parent / "proposals"
DEFAULT_TRACE_DB = Path.home() / ".claude" / "hermes" / "trace" / "traces.db"
DEFAULT_BUDGET_LOG = Path("/tmp/hermes-evolution-calls.jsonl")


def _parse_budget_arg(arg: str) -> dict:
    """Parse 'tokens=200000,time=1200,calls=500' -> dict."""
    out: dict = {}
    for piece in arg.split(","):
        if not piece.strip():
            continue
        if "=" not in piece:
            raise ValueError(f"bad budget piece: {piece!r}")
        k, v = piece.split("=", 1)
        out[k.strip()] = int(v.strip())
    return out


def cmd_run(args: argparse.Namespace) -> int:
    skills, commands = default_claude_dirs()
    if args.skills_root:
        skills = [Path(p) for p in args.skills_root]
    if args.commands_root:
        commands = [Path(p) for p in args.commands_root]

    budget_cfg = _parse_budget_arg(args.budget) if args.budget else {}
    budget = Budget(
        max_tokens=budget_cfg.get("tokens", 200_000),
        max_seconds=budget_cfg.get("time", 1200),
        max_calls=budget_cfg.get("calls", 500),
        log_path=Path(args.log) if args.log else DEFAULT_BUDGET_LOG,
    )

    proposals_root = Path(args.proposals_root) if args.proposals_root else DEFAULT_PROPOSALS_ROOT
    trace_db = Path(args.trace_db) if args.trace_db else DEFAULT_TRACE_DB

    report = daemon_run(
        skills_roots=skills,
        commands_roots=commands,
        trace_db=trace_db,
        proposals_root=proposals_root,
        budget=budget,
        max_skills=args.max_skills,
        random_seed=args.seed,
        timeout_per_call=args.timeout,
    )

    print(json.dumps(report.to_dict(), indent=2, default=str))
    return 0


def cmd_list_proposals(args: argparse.Namespace) -> int:
    root = Path(args.proposals_root) if args.proposals_root else DEFAULT_PROPOSALS_ROOT
    props = list_proposals(root)
    if args.json:
        print(json.dumps(props, indent=2, default=str))
    else:
        if not props:
            print("(no proposals)")
            return 0
        for p in props:
            warn = " [JUDGE UNRELIABLE]" if p.get("judge_unreliable") else ""
            print(f"{p['id']}  op={p.get('operator', '?')}  skill={p.get('skill_name', '?')}{warn}")
    return 0


def cmd_apply_proposal(args: argparse.Namespace) -> int:
    root = Path(args.proposals_root) if args.proposals_root else DEFAULT_PROPOSALS_ROOT
    proposal_dir = root / args.proposal_id
    if not proposal_dir.is_dir():
        print(f"error: proposal not found: {proposal_dir}", file=sys.stderr)
        return 2
    try:
        target = do_apply(proposal_dir, yes=args.yes, dry_run=args.dry_run)
    except FileNotFoundError as e:
        print(f"error: {e}", file=sys.stderr)
        return 3
    except PermissionError as e:
        print(f"refused: {e}. Re-run with --yes if you're sure.", file=sys.stderr)
        return 4
    if args.dry_run:
        print(f"DRY RUN — would write {target}")
    else:
        print(f"applied → {target}")
    return 0


def cmd_eval(args: argparse.Namespace) -> int:
    from hermes.evolution.candidates import load_candidate
    from hermes.evolution.eval import evaluate, sample_traces

    orig = load_candidate(Path(args.original))
    mut = load_candidate(Path(args.mutant))
    budget = Budget(max_tokens=500_000, max_seconds=600, max_calls=200)
    trace_db = Path(args.trace_db) if args.trace_db else DEFAULT_TRACE_DB
    traces = sample_traces(trace_db, orig.name, limit=10)
    res = evaluate(orig, mut, traces=traces, budget=budget)
    print(json.dumps(res.to_dict(), indent=2))
    return 0


def cmd_propose(args: argparse.Namespace) -> int:
    from hermes.evolution.candidates import load_candidate
    from hermes.evolution.proposals import write_proposal

    orig = load_candidate(Path(args.original))
    mut_raw = Path(args.mutant).read_text(encoding="utf-8")
    root = Path(args.proposals_root) if args.proposals_root else DEFAULT_PROPOSALS_ROOT
    prop_dir = write_proposal(
        root,
        skill_name=orig.name,
        skill_path=orig.path,
        original_raw=orig.raw,
        mutant_raw=mut_raw,
        evaluation={"axes": {}, "status": "manual"},
        operator="manual",
        rationale="Manually-crafted proposal (cli propose).",
    )
    print(str(prop_dir))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hermes-evolution", description="GEPA-style evolution daemon")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="run one daemon pass")
    p_run.add_argument("--skills-root", action="append", help="override skill roots (repeatable)")
    p_run.add_argument("--commands-root", action="append", help="override command roots (repeatable)")
    p_run.add_argument("--trace-db", help="path to subagent B trace DB")
    p_run.add_argument("--proposals-root", help="output dir for proposals")
    p_run.add_argument("--budget", default="tokens=200000,time=1200,calls=500",
                       help="budget caps: tokens=N,time=SECS,calls=N")
    p_run.add_argument("--max-skills", type=int, default=20)
    p_run.add_argument("--seed", type=int, default=None)
    p_run.add_argument("--timeout", type=float, default=30.0, help="per-subprocess timeout (s)")
    p_run.add_argument("--log", help="budget call log path")
    p_run.set_defaults(func=cmd_run)

    p_list = sub.add_parser("list-proposals", help="enumerate proposals")
    p_list.add_argument("--proposals-root")
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_list_proposals)

    p_apply = sub.add_parser("apply-proposal", help="apply a proposal to the skill")
    p_apply.add_argument("proposal_id")
    p_apply.add_argument("--proposals-root")
    p_apply.add_argument("--yes", action="store_true", help="required for actual write")
    p_apply.add_argument("--dry-run", action="store_true")
    p_apply.set_defaults(func=cmd_apply_proposal)

    p_eval = sub.add_parser("eval", help="manually evaluate (original, mutant) pair")
    p_eval.add_argument("--original", required=True)
    p_eval.add_argument("--mutant", required=True)
    p_eval.add_argument("--trace-db")
    p_eval.set_defaults(func=cmd_eval)

    p_prop = sub.add_parser("propose", help="write a manual proposal")
    p_prop.add_argument("--original", required=True)
    p_prop.add_argument("--mutant", required=True)
    p_prop.add_argument("--proposals-root")
    p_prop.set_defaults(func=cmd_propose)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
