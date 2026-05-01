"""Hermes Memory CLI.

``python -m hermes.memory.cli {search|append|compact|stats|bootload|recent|serve}``

Thin wrapper around ``store.MemoryStore`` + ``compact.run_compaction`` +
``bootloader.emit_hook_output``. Everything outputs JSON on stdout for easy
integration with hooks and shell pipelines.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from .bootloader import emit_hook_output, build_payload
from .compact import run_compaction
from .store import MemoryStore, VALID_KINDS


def _db(args: argparse.Namespace) -> MemoryStore:
    from .server import default_db_path
    path = Path(args.db).expanduser() if args.db else default_db_path()
    return MemoryStore(path)


def cmd_search(args: argparse.Namespace) -> int:
    s = _db(args)
    rows = s.search(args.query, k=args.k, kinds=args.kind or None)
    print(json.dumps([r.to_dict() for r in rows], ensure_ascii=False, indent=2))
    return 0


def cmd_append(args: argparse.Namespace) -> int:
    s = _db(args)
    meta = json.loads(args.meta) if args.meta else {}
    out = s.append(args.kind, args.content, meta=meta)
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_upsert_source(args: argparse.Namespace) -> int:
    s = _db(args)
    meta = json.loads(args.meta) if args.meta else {}
    out = s.upsert_by_source(args.kind, args.content, args.source_file, meta=meta)
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_recent(args: argparse.Namespace) -> int:
    s = _db(args)
    rows = s.recent(kind=args.kind, limit=args.limit)
    print(json.dumps([r.to_dict() for r in rows], ensure_ascii=False, indent=2))
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    s = _db(args)
    print(json.dumps(s.stats().to_dict(), ensure_ascii=False, indent=2))
    return 0


def cmd_compact(args: argparse.Namespace) -> int:
    s = _db(args)
    res = run_compaction(
        s,
        chunk_chars=args.chunk_chars,
        min_age_seconds=args.min_age,
        max_chunks=args.max_chunks,
        timeout=args.timeout,
        kind=args.kind,
    )
    print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
    return 0 if res.status in ("ok", "skipped") else 1


def cmd_bootload(args: argparse.Namespace) -> int:
    s = _db(args)
    if args.raw:
        # Raw payload (debug-friendly)
        print(json.dumps(build_payload(s, char_budget=args.budget).to_dict(), indent=2, ensure_ascii=False))
    else:
        # Hook-shaped output (single-line deterministic)
        sys.stdout.write(emit_hook_output(s, char_budget=args.budget))
        sys.stdout.write("\n")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from . import server as srv
    store = _db(args)
    srv.serve(store=store)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hermes.memory", description="Hermes memory CLI")
    p.add_argument("--db", help="Override DB path (env HERMES_MEMORY_DB also honoured).")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("search")
    sp.add_argument("query")
    sp.add_argument("-k", type=int, default=5)
    sp.add_argument("--kind", action="append", help="May be passed multiple times.")
    sp.set_defaults(func=cmd_search)

    ap = sub.add_parser("append")
    ap.add_argument("--kind", required=True, choices=sorted(VALID_KINDS))
    ap.add_argument("--content", required=True)
    ap.add_argument("--meta", help="JSON object string.")
    ap.set_defaults(func=cmd_append)

    up = sub.add_parser(
        "upsert-source",
        help="Replace rows whose meta.source_file matches, then insert new.",
    )
    up.add_argument("--kind", required=True, choices=sorted(VALID_KINDS))
    up.add_argument("--content", required=True)
    up.add_argument("--source-file", required=True, dest="source_file")
    up.add_argument("--meta", help="JSON object string.")
    up.set_defaults(func=cmd_upsert_source)

    rp = sub.add_parser("recent")
    rp.add_argument("--kind")
    rp.add_argument("--limit", type=int, default=10)
    rp.set_defaults(func=cmd_recent)

    stp = sub.add_parser("stats")
    stp.set_defaults(func=cmd_stats)

    cp = sub.add_parser("compact")
    cp.add_argument("--chunk-chars", type=int, default=4000)
    cp.add_argument("--min-age", type=float, default=86400.0)
    cp.add_argument("--max-chunks", type=int, default=10)
    cp.add_argument("--timeout", type=float, default=60.0)
    cp.add_argument("--kind")
    cp.set_defaults(func=cmd_compact)

    bp = sub.add_parser("bootload")
    bp.add_argument("--budget", type=int, default=3600)
    bp.add_argument("--raw", action="store_true", help="Emit debug payload rather than hook JSON.")
    bp.set_defaults(func=cmd_bootload)

    serve_p = sub.add_parser("serve", help="Run the MCP stdio server (for Claude Code integration).")
    serve_p.set_defaults(func=cmd_serve)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
