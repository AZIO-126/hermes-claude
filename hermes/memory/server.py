"""Hermes Memory MCP stdio server.

A minimal, hand-rolled MCP (Model Context Protocol) server speaking JSON-RPC
2.0 over stdin/stdout. We hand-roll it instead of depending on the official
``mcp`` SDK because that package requires Python >=3.10 and we want this
stack to work on the stock macOS system Python (3.9).

Protocol surface we implement (per MCP spec, version 2024-11-05):

  * ``initialize`` — returns ``serverInfo`` and ``capabilities.tools``
  * ``notifications/initialized`` — client handshake ACK (no response)
  * ``tools/list``  — enumerate our 4 tools
  * ``tools/call``  — dispatch to one of them
  * ``ping``         — healthcheck

Tools exposed:

  * ``memory_search(query, k=5, kinds=[])``
  * ``memory_append(kind, content, meta={})``
  * ``memory_recent(kind=None, limit=10)``
  * ``memory_stats()``

Design cites:

* MCP surface derived from spec at https://modelcontextprotocol.io (2024-11-05).
* Tool naming follows Hermes' ``tools/memory_tool.py`` style: single verb-noun
  names, result is a JSON-serialisable dict.
* Error handling mirrors ``tools/registry.py:tool_error`` (hermes) — we wrap
  exceptions as ``{"success": false, "error": "..."}`` inside the tool-result
  content block rather than letting them propagate as JSON-RPC errors,
  because the model reads the error text either way but the latter is
  harder to debug from a hook log.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .store import MemoryStore, MemoryRow, VALID_KINDS

logger = logging.getLogger(__name__)

SERVER_NAME = "hermes-memory"
SERVER_VERSION = "0.1.0"
PROTOCOL_VERSION = "2024-11-05"


# ---------------------------------------------------------------------------
# Default DB path
# ---------------------------------------------------------------------------
def default_db_path() -> Path:
    """Resolve the DB location from env, with a sensible fallback."""
    env = os.environ.get("HERMES_MEMORY_DB")
    if env:
        return Path(env).expanduser()
    home = Path(os.environ.get("HOME", "."))
    return home / ".claude" / "hermes" / "memory.db"


# ---------------------------------------------------------------------------
# Tool schemas
# ---------------------------------------------------------------------------
TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "name": "memory_search",
        "description": (
            "Full-text search against persistent cross-session memory. "
            "Returns up to k rows ranked by BM25 + recency. Compacted "
            "summaries are preferred over their source raw rows."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search phrase; FTS5 OR-joined across tokens."},
                "k": {"type": "integer", "default": 5, "minimum": 1, "maximum": 50},
                "kinds": {
                    "type": "array",
                    "items": {"type": "string", "enum": sorted(VALID_KINDS)},
                    "description": "Optional filter; omit for all kinds.",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_append",
        "description": (
            "Persist a new memory row. Deduplicates against existing rows "
            "by (kind, normalized content) hash."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": sorted(VALID_KINDS)},
                "content": {"type": "string"},
                "meta": {"type": "object", "description": "Arbitrary JSON metadata."},
            },
            "required": ["kind", "content"],
        },
    },
    {
        "name": "memory_recent",
        "description": "Return the most recently stored memory rows, newest-first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": sorted(VALID_KINDS) + ["compacted"],
                    "description": "Filter by kind; omit for all raw kinds combined.",
                },
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 200},
            },
        },
    },
    {
        "name": "memory_stats",
        "description": "Return DB-level stats: row counts, schema version, last compaction.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


# ---------------------------------------------------------------------------
# Tool dispatch
# ---------------------------------------------------------------------------
class ToolDispatcher:
    def __init__(self, store: MemoryStore) -> None:
        self.store = store
        self._handlers: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
            "memory_search": self._memory_search,
            "memory_append": self._memory_append,
            "memory_recent": self._memory_recent,
            "memory_stats": self._memory_stats,
        }

    def call(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        handler = self._handlers.get(name)
        if handler is None:
            return {"success": False, "error": f"unknown tool {name!r}"}
        try:
            return handler(args or {})
        except Exception as e:
            logger.exception("tool %s failed", name)
            return {
                "success": False,
                "error": f"{type(e).__name__}: {e}",
                "traceback": traceback.format_exc(limit=3),
            }

    # -- handlers --
    def _memory_search(self, args: Dict[str, Any]) -> Dict[str, Any]:
        query = args.get("query", "")
        k = int(args.get("k", 5))
        kinds = args.get("kinds") or None
        rows = self.store.search(query, k=k, kinds=kinds)
        return {"success": True, "count": len(rows), "rows": [r.to_dict() for r in rows]}

    def _memory_append(self, args: Dict[str, Any]) -> Dict[str, Any]:
        kind = args.get("kind", "")
        content = args.get("content", "")
        meta = args.get("meta") or {}
        res = self.store.append(kind, content, meta=meta)
        return {"success": True, **res}

    def _memory_recent(self, args: Dict[str, Any]) -> Dict[str, Any]:
        kind = args.get("kind")
        limit = int(args.get("limit", 10))
        rows = self.store.recent(kind=kind, limit=limit)
        return {"success": True, "count": len(rows), "rows": [r.to_dict() for r in rows]}

    def _memory_stats(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return {"success": True, "stats": self.store.stats().to_dict()}


# ---------------------------------------------------------------------------
# JSON-RPC framing
# ---------------------------------------------------------------------------
def _make_response(id_: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _make_error(id_: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def _tool_result_envelope(payload: Dict[str, Any]) -> Dict[str, Any]:
    """MCP ``tools/call`` result shape: a ``content`` array of typed parts."""
    is_err = not payload.get("success", True)
    return {
        "content": [
            {"type": "text", "text": json.dumps(payload, sort_keys=True, ensure_ascii=False)}
        ],
        "isError": bool(is_err),
    }


# ---------------------------------------------------------------------------
# Server loop
# ---------------------------------------------------------------------------
def handle_message(msg: Dict[str, Any], dispatcher: ToolDispatcher) -> Optional[Dict[str, Any]]:
    """Process one parsed JSON-RPC message. Return response dict, or None
    for notifications (no response expected).
    """
    method = msg.get("method")
    id_ = msg.get("id")
    params = msg.get("params") or {}

    # Notifications have no id and expect no response.
    is_notification = "id" not in msg

    if method == "initialize":
        return _make_response(id_, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        })

    if method == "notifications/initialized":
        return None  # no response for notifications

    if method == "tools/list":
        return _make_response(id_, {"tools": TOOL_SCHEMAS})

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if not name:
            return _make_error(id_, -32602, "missing tools/call param 'name'")
        payload = dispatcher.call(name, args)
        return _make_response(id_, _tool_result_envelope(payload))

    if method == "ping":
        return _make_response(id_, {})

    if is_notification:
        return None
    return _make_error(id_, -32601, f"method not found: {method}")


def serve(
    *,
    stdin=None,
    stdout=None,
    store: Optional[MemoryStore] = None,
) -> None:
    """Run the stdio server loop.

    Reads one JSON message per line from ``stdin``, writes one JSON message
    per line to ``stdout``. This is the "newline-delimited JSON" flavour of
    MCP — fine for our hand-rolled client in tests; the real Claude Code
    client also accepts it.
    """
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout
    if store is None:
        store = MemoryStore(default_db_path())
    dispatcher = ToolDispatcher(store)

    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as e:
            err = _make_error(None, -32700, f"parse error: {e}")
            stdout.write(json.dumps(err) + "\n")
            stdout.flush()
            continue
        try:
            resp = handle_message(msg, dispatcher)
        except Exception as e:
            logger.exception("handler crashed")
            resp = _make_error(msg.get("id"), -32603, f"internal error: {e}")
        if resp is not None:
            stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            stdout.flush()


def main() -> None:  # pragma: no cover - entry point
    logging.basicConfig(
        level=os.environ.get("HERMES_LOG_LEVEL", "WARNING"),
        format="[hermes-memory] %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    serve()


if __name__ == "__main__":  # pragma: no cover
    main()
