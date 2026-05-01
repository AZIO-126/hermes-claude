# hermes-claude

> Self-evolving agent scaffolding for Claude Code — persistent memory, trace-driven observability, and (optional) nightly skill mutation, all wired into the session lifecycle via hooks.

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Status: v0.9-active](https://img.shields.io/badge/status-v0.9--active-green)
![Platform: macOS / Linux](https://img.shields.io/badge/platform-macOS%20%7C%20Linux-lightgrey)

## What this adds on top of vanilla Claude Code

### 1. Memory — three layers, deduplicated

| Layer | Store | Purpose |
|---|---|---|
| Session bootload | SQLite FTS5 (`~/.claude/hermes/memory.db`) | Auto-injected into each new session (≤ 3600 chars) |
| Markdown backup | `_claude-memory/*.md` (your project) | Human-readable, Git-friendly, the source of truth |
| Vector recall (optional) | ChromaDB (separate install) | Semantic search across consolidated memories |

Without Hermes, Claude Code has no cross-session memory beyond `CLAUDE.md`. Hermes adds an FTS-indexed store that the SessionStart hook injects into every new session — you stop losing context.

### 2. Observability — trace hooks

Five Claude Code lifecycle hooks stream structured events to JSONL + SQLite:

- `SessionStart` — bootload memory
- `UserPromptSubmit` — every turn, with `iters_since_skill` counter
- `PostToolUse` — tool name, latency, status, mirror Markdown writes to memory
- `Stop` — session-level aggregates
- `PreCompact` — warn when auto-compaction fires

The trace DB (`~/.claude/hermes/trace/traces.db`) gives you per-turn observability. Use `nudges` table queries to spot repeated tool patterns or skill churn that warrants offline analysis.

### 3. Evolution — nightly skill mutation (optional)

A launchd daemon at 3:30 AM daily reads recent traces, identifies skills that consistently get nudged but unaddressed, generates mutation proposals to `evolution/proposals/`, and surfaces them at next session start. Inspired by [GEPA](https://arxiv.org/abs/2401.10079) — genetic prompt evolution applied to your skill corpus.

Disabled by default until you actually have enough traces (typically 1-2 weeks) to make mutation signal-to-noise positive.

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/AZIO-126/hermes-claude/main/install.sh | bash
```

See [INSTALL.md](./INSTALL.md) for prerequisites, optional flags (`--enable-auto-approve`, `--no-evolution`), uninstall, and troubleshooting.

## Architecture

```
Claude Code session
   ↑ SessionStart bootload (≤3600 chars from FTS index)
   ↓ UserPromptSubmit / PostToolUse / Stop / PreCompact hooks
   ↓
trace/jsonl + trace/traces.db (SQLite)
                ↓ (3:30 AM)
                evolution daemon
                ↓
                evolution/proposals/<skill>-<timestamp>.md  (review before applying)

memory.db (SQLite FTS5)  ←──  hooks/memory-mirror.py  ←──  any *.md write under _claude-memory/
                                                            (auto-mirrored from Edit/Write tool calls)
```

Three layers, three responsibilities, no tight coupling. The memory layer doesn't know about traces; the trace layer doesn't know about evolution; the evolution layer reads both but writes neither.

## How does this compare to `thedotmack/claude-mem`?

| | hermes-claude | claude-mem |
|---|---|---|
| Memory store | Local SQLite FTS5 + Markdown backup | SQLite FTS5 + ChromaDB |
| Trace layer | Yes (5 hooks → JSONL + DB) | Yes (different schema) |
| Self-mutation | Evolution daemon (proposals only — you review) | No |
| Vector search | Optional, separate install | Bundled |
| Web viewer | No (CLI only) | Yes (port 37777) |
| Token-savings layered retrieval | No (single bootload) | Yes (3-layer search → timeline → details) |
| Calendar sync hook | Optional (separate package) | No |

`hermes-claude` and `claude-mem` overlap on memory + trace and **diverge** on:
- `claude-mem` invests in **token-efficient retrieval** (3-layer progressive disclosure)
- `hermes-claude` invests in **autonomous evolution** (nightly mutation proposals) and a **clean separation between mirror-able Markdown source-of-truth + indexed FTS store**

If you mostly want zero-config memory recall in Claude Code, `claude-mem` is more featureful. If you want to **hack on the agent loop yourself** (write your own evolution rules, plug in calendar/email/task producers, customize bootload heuristics), Hermes is more legible — the whole module is < 5000 lines of Python.

## Status

**v0.9-active** — memory + trace layers are stable and dogfooded daily. Evolution layer is scaffolded but the daemon mostly emits low-quality proposals until enough trace data accumulates. Not battle-tested in adversarial environments.

## License

MIT. See [LICENSE](LICENSE).

## Acknowledgements

Built on the lifecycle-hooks architecture Anthropic exposes via Claude Code, with conceptual debts to:

- **GEPA** — genetic prompt evolution
- **Karpathy's LLM Knowledge Base** — separation of long-term knowledge from short-term context
- **Subconscious-AI / Mem0 / OpenMemory** — practical memory schemas that proved this pattern works
