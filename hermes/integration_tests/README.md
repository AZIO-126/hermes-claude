# Hermes Integration Tests

End-to-end scenarios exercising Memory + Trace + Evolution subsystems TOGETHER, against the real modules (not mocks of our own code). Only the LLM subprocess is mocked, via `HERMES_CLAUDE_CMD` pointing at a deterministic shell script.

## Scenarios

| File | What it proves |
|---|---|
| `test_e1_full_pipeline.py` | 6 PostToolUse events + Stop → trace DB + JSONL + memory append/search round-trip |
| `test_e2_mcp_jsonrpc.py` | Memory MCP server JSON-RPC: handshake, notifications, append/search/recent round-trip, cross-process durability, FTS5 ranking, malformed input |
| `test_e3_evolution_daemon.py` | Evolution CLI subprocess: seeded trace DB with edge-case tag → proposal dir; no-traces case skips skill |
| `test_e4_hook_robustness.py` | 14 parametric cases — corrupted JSON, empty stdin, missing keys, corrupt SQLite, missing DB all exit 0 |
| `test_e5_bootloader_determinism.py` | Bootloader emits byte-identical output across two invocations (raw, tight-budget, compacted) |
| `test_e6_concurrent_writers.py` | 4 processes × 100 ops/each on shared trace DB + memory DB; PRAGMA integrity_check ok; counts match |
| `test_e7_24h_dry_run.py` | Compressed day-in-the-life workload (160 hook events + 3 evolution runs + FTS5 burst); wall-clock + peak-RSS envelope; writes `INTEGRATION_REPORT.md` |

## Run

```bash
python3 -m pytest hermes/integration_tests -v
```

Fixtures in `conftest.py` install a mock `claude` shell script and redirect all state to `tmp_path`. Your real `~/.claude/settings.json` and the live trace/memory DBs are NOT touched.

## Boundary rules honoured

- No paid API. Every path that would call `claude --print` is mocked.
- Real hook scripts invoked as subprocesses (not imported) — proves the actual hook wiring would work in production.
- All state in tmp dirs; env-var overrides used (`HERMES_TRACE_HOME`, `HERMES_MEMORY_DB`).
