"""Hermes Trace CLI — ``python -m hermes.trace.cli <cmd>``.

Subcommands:

- ``stats``                 — totals per tool, nudge counts.
- ``nudges [--session] [--kind]`` — list recent nudges.
- ``synth <nudge_id>``      — re-synthesize a draft file for a nudge.
- ``rotate``                — force JSONL rotation + VACUUM.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, List, Optional

from .nudge import NudgeEngine
from .store import TraceStore, default_trace_home
from .synth import synthesize


def _cmd_stats(args: argparse.Namespace) -> int:
    store = TraceStore(default_trace_home())
    conn = store._connect()  # internal but stable within the package
    tool_counts = conn.execute(
        "SELECT tool_name, COUNT(*) FROM tool_events GROUP BY tool_name"
        " ORDER BY 2 DESC LIMIT 25"
    ).fetchall()
    session_count = conn.execute(
        "SELECT COUNT(*) FROM sessions"
    ).fetchone()[0]
    nudge_counts = conn.execute(
        "SELECT kind, COUNT(*) FROM nudges GROUP BY kind ORDER BY 2 DESC"
    ).fetchall()
    print(
        json.dumps(
            {
                "sessions": int(session_count),
                "tool_events_top": [
                    {"tool_name": r[0], "count": int(r[1])}
                    for r in tool_counts
                ],
                "nudges_by_kind": [
                    {"kind": r[0], "count": int(r[1])} for r in nudge_counts
                ],
            },
            indent=2,
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    store.close()
    return 0


def _cmd_nudges(args: argparse.Namespace) -> int:
    store = TraceStore(default_trace_home())
    rows = store.list_nudges(
        session_id=args.session, kind=args.kind, limit=args.limit
    )
    print(
        json.dumps(
            [
                {
                    "id": r.id,
                    "session_id": r.session_id,
                    "ts": r.ts,
                    "kind": r.kind,
                    "rule": r.rule,
                    "delivered": r.delivered,
                    "synth_file": r.synth_file,
                    "payload": json.loads(r.payload_json or "{}"),
                }
                for r in rows
            ],
            indent=2,
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    store.close()
    return 0


def _cmd_synth(args: argparse.Namespace) -> int:
    store = TraceStore(default_trace_home())
    rows = store.list_nudges(limit=5000)
    target = next((r for r in rows if r.id == args.nudge_id), None)
    if target is None:
        sys.stderr.write(f"no nudge with id={args.nudge_id}\n")
        store.close()
        return 2
    res = synthesize(store=store, nudge=target, mode=args.mode)
    print(json.dumps({"path": str(res.path), "mode": res.mode,
                       "bytes": res.bytes_written}, indent=2))
    store.close()
    return 0


def _cmd_rotate(args: argparse.Namespace) -> int:
    store = TraceStore(default_trace_home())
    current = store.current_jsonl()
    if current.exists() and current.stat().st_size > 0:
        store._rotate(current)
    try:
        conn = store._connect()
        conn.execute("VACUUM")
    except Exception as e:
        sys.stderr.write(f"vacuum failed: {e}\n")
    print(json.dumps({"rotated": True, "current": str(current)}))
    store.close()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="hermes.trace.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_stats = sub.add_parser("stats", help="summary counts")
    p_stats.set_defaults(func=_cmd_stats)

    p_nudges = sub.add_parser("nudges", help="list nudges")
    p_nudges.add_argument("--session", default=None)
    p_nudges.add_argument("--kind", default=None)
    p_nudges.add_argument("--limit", type=int, default=50)
    p_nudges.set_defaults(func=_cmd_nudges)

    p_synth = sub.add_parser("synth", help="synthesize draft from nudge")
    p_synth.add_argument("nudge_id", type=int)
    p_synth.add_argument("--mode", choices=["rule", "llm"], default="rule")
    p_synth.set_defaults(func=_cmd_synth)

    p_rot = sub.add_parser("rotate", help="force JSONL rotation + VACUUM")
    p_rot.set_defaults(func=_cmd_rotate)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
