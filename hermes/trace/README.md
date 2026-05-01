# hermes/trace — Trace + Nudge subsystem

A Claude-Code-native equivalent of Hermes' `_iters_since_skill` nudge
loop (`run_agent.py:1209, 1331, 11318`). This subsystem:

1. **Collects traces** via a PostToolUse hook — append-only JSONL plus
   an indexed SQLite DB.
2. **Aggregates per-turn** via a Stop hook — writes session summary,
   evaluates nudge rules.
3. **Emits Nudges** when workflows look skill-worthy (≥10 tool
   iterations since last skill save; or a multi-tool workflow; or a
   retry-heavy error pattern).
4. **Synthesizes drafts** under `drafts/` — rule-based by default, or
   LLM-assisted via `claude --print` (mockable through
   `HERMES_CLAUDE_CMD`).

## Layout

```
hermes/trace/
├── SPEC.md                 # design doc (read first)
├── store.py                # JSONL + SQLite store (redaction, rotation)
├── nudge.py                # rule engine (R1–R4)
├── synth.py                # draft synthesizer (rule / llm)
├── cli.py                  # python -m hermes.trace.cli
├── hooks/
│   ├── post_tool_use.py    # trace collector (cache-safe empty stdout)
│   ├── stop.py             # summary + nudge dispatcher
│   ├── pre_compact.py      # flush/rotate
│   └── user_prompt_submit.py  # nudge redelivery fallback
└── tests/                  # pytest, stdlib-only
```

## Running tests

```bash
cd /private/tmp/claude-work-B
python -m pytest hermes/trace/tests -v
```

All 42 pass + 1 xfail (R4 cross-session repeat detection — deferred).

## Wiring into Claude Code

See `INTEGRATION_NOTES.md` at the repo root for the exact JSON splice
to add to `~/.claude/settings.json` (we do **not** apply it).

## Environment variables

| Var | Default | Meaning |
|---|---|---|
| `HERMES_TRACE_HOME` | `~/.claude/hermes/trace` | Root directory for DB + JSONL + drafts. |
| `HERMES_SKILL_NUDGE_INTERVAL` | `10` | R1 threshold. |
| `HERMES_TOOL_SEQUENCE_NUDGE_MIN` | `5` | R2 threshold. |
| `HERMES_ERROR_RETRY_CONSECUTIVE` | `3` | R3 streak. |
| `HERMES_ERROR_SESSION_TOTAL` | `5` | R3 session total. |
| `HERMES_SYNTH_MODE` | `rule` | `rule` or `llm`. |
| `HERMES_CLAUDE_CMD` | (PATH lookup) | Path to fake `claude --print` for tests. |
| `HERMES_TRACE_ROTATE_BYTES` | `10485760` | JSONL rotation threshold. |
| `HERMES_REDACT_PREVIEW_BYTES` | `512` | Preview truncation. |
| `HERMES_MEMORY_MCP_CMD` | unset | Optional subagent-A MCP server for similar-trace lookup. |

## CLI

```bash
python -m hermes.trace.cli stats
python -m hermes.trace.cli nudges --session <id> --kind skill_review
python -m hermes.trace.cli synth <nudge_id> --mode rule
python -m hermes.trace.cli rotate
```

## Cross-agent integration

- **Subagent A (`hermes/memory/`)** — `user_prompt_submit.py` calls A's
  MCP server via subprocess when `HERMES_MEMORY_MCP_CMD` is set. No
  Python import dependency.
- **Subagent C (`hermes/evolution/`)** — reads `nudges` table +
  `drafts/` directory to propose PRs. Our schema is stable; see SPEC
  §4.2 for columns.
