# hermes-memory

Persistent cross-session memory for Claude Code. Stdlib-only Python;
stores raw and compacted memories in SQLite with FTS5, serves them via
an MCP stdio server, and compacts them offline using `claude --print`.

See `SPEC.md` for the full design doc and Hermes-source reference map.

## Layout

```
hermes/memory/
├── __init__.py
├── SPEC.md          design / architecture (read first)
├── README.md        this file
├── store.py         SQLite + FTS5 storage, fcntl locking
├── compact.py       offline compactor (subprocess → claude --print)
├── bootloader.py    SessionStart hook payload (byte-deterministic)
├── server.py        hand-rolled MCP stdio server (JSON-RPC 2.0)
├── cli.py           `python -m hermes.memory.cli ...` entrypoint
└── tests/
    ├── conftest.py          auto-installs a fake `claude` mock
    ├── test_store.py
    ├── test_compact.py
    ├── test_bootloader.py
    ├── test_server.py
    └── test_regression/
        ├── test_followup_recall.py
        ├── test_latency.py
        └── test_compaction_size.py
```

## Quick start

```bash
# 1. Append a memory
python3 -m hermes.memory.cli append \
    --kind preference --content "User likes concise replies"

# 2. Search it back
python3 -m hermes.memory.cli search "concise replies"

# 3. See stats
python3 -m hermes.memory.cli stats

# 4. Emit the SessionStart hook payload (used by the hook glue)
python3 -m hermes.memory.cli bootload

# 5. Run the MCP server manually (Claude Code invokes this for you via mcp.json)
python3 -m hermes.memory.cli serve

# 6. Offline compact anything older than 24h
HERMES_CLAUDE_CMD=claude python3 -m hermes.memory.cli compact
```

Default DB location: `$HOME/.claude/hermes/memory.db`. Override with
`--db <path>` or `HERMES_MEMORY_DB=<path>`.

## Tests

```bash
cd /private/tmp/claude-work-A
python3 -m pytest hermes/memory/tests -v
```

All 53 tests run in ~1.5s on a 2023 MacBook Pro. No network, no real
LLM calls — the `conftest.py` autouse fixture replaces `claude` with a
shell-script mock.

## How to extend

- **Add a new memory kind**: add to `VALID_KINDS` in `store.py`, add a
  title in `bootloader._KIND_ORDER` / `kind_titles`, add a test. The
  schema is kind-agnostic so no DDL changes.
- **Add a new MCP tool**: append a schema to `server.TOOL_SCHEMAS`,
  add a handler method on `ToolDispatcher`, wire it in `_handlers`.
  The JSON-RPC plumbing handles the rest.
- **Swap BM25 for something else**: modify `store.search` to compute
  a custom rank. FTS5 accepts user-defined ranking functions via
  `fts5_api` but keeping it in Python is simpler.
- **Add a second memory backend**: mirror `agent/memory_manager.py`'s
  provider pattern — introduce a `MemoryProvider` ABC, make
  `MemoryStore` one implementation, expose a manager in `server.py`.

## Integration

See `INTEGRATION_NOTES.md` at repo root. This package is deliberately
self-contained; the sibling agents' work (hermes/trace/, hermes/evolution/)
and the integration glue for `settings.json` / `mcp.json` live outside.

## Zero-spend guarantee

The only path to any paid LLM is `compact.run_compaction` calling
`<HERMES_CLAUDE_CMD> --print`. Tests force `HERMES_CLAUDE_CMD` to a
mock shell script via the autouse `_default_mock` fixture in
`conftest.py`, so nothing that runs via `pytest` can reach the real
binary.
