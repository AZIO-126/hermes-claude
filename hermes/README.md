# Hermes v0.9-active

Self-evolving agent scaffolding for Claude Code — persistent memory, trace-driven observability, and scheduled calendar sync, all wired into the session lifecycle via Claude Code hooks + MCP.

Part of the [`claude-config`](https://github.com/AZIO-126/claude-config) repo; lives at `.claude/hermes/`.

## What this adds on top of vanilla Claude Code

### 1. Memory (three layers, deduplicated)

| Layer | Store | Purpose |
| --- | --- | --- |
| Session bootload | SQLite FTS5 (`hermes/memory.db`) via MCP | auto-injected into each new session (≤ 3600 chars) |
| Obsidian backup | `_claude-memory/*.md` | human-readable, Git-friendly |
| Vector recall | MemPalace (ChromaDB) | semantic search across all consolidated memories |

Before v0.9 the only layer was the Obsidian md files, retrieved manually. Now the FTS SQLite is bootloaded at session start — you stop losing context between sessions.

### 2. Observability — trace hooks

Four Claude Code hooks stream to JSONL + SQLite:

- `UserPromptSubmit` — every turn, with iters_since_skill counter
- `PostToolUse` — tool name, latency, status
- `Stop` — session-level aggregates
- `PreCompact` — warn when auto-compaction fires

Enables downstream behavior analysis and a nudge engine (planned v1.0).

### 3. Calendar sync (v0.9-active highlight)

Three launchd crons compose the daily loop:

| Cron | Time (PDT) | Job |
| --- | --- | --- |
| `hermes-calendar-sync` | 07:45 | Google Calendar → `reminders.md` (dedup + merge) |
| `hermes-reminders-validate` | 08:00 | Check day-of-week / course consistency, WeChat alert on mismatch |
| `/dream` | 23:00 | Nightly memory consolidation |
| `/daily-plan` | 23:30 | Next-day schedule generation |

Hardening:

- **Atomic writes** — tempfile + fsync + `os.replace`, never a half-written reminders.md
- **Summary sanitization** — newlines in event titles can't inject fake bullet items
- **Soft-fail on missing token** — first-run without OAuth exits 0, doesn't spam errors
- **Python pinning** — cron pins `/opt/anaconda3/bin/python3` because launchd doesn't inherit shell PATH; `/usr/bin/python3` (system Python 3.9) lacks `googleapiclient`, which used to silently fail
- **WeChat alert on ImportError (RC=3)** — remote-op friendly; you get a message if the Python env breaks

### 4. Evolution daemon (scaffolded, not auto-running)

- GEPA Pareto-front selection for skill mutations
- Phase 4 auto-cron intentionally deferred — manual `/skill-evolve` only for now

### 5. Safety hardening pre-ship

- Partial-token leak fixed in trace output
- user_id redaction in JSONL
- Race-safe writes
- Summary-injection defense in calendar sync
- Python EOL: 3.9 → 3.12

## Test coverage

305 → 316 passing (1 xfail). New this release:

- `test_google_fetcher.py` — 11 tests covering auth refresh, expired-token soft-fail, multi-calendar merge, HTTP 5xx per-calendar degradation, CLI soft-fail path
- Property-based tests on reminder line parser
- Atomic-write monkeypatch tests (simulate `os.replace` failure)

## Design principles this release embodies

- **Shadow-first**: `HERMES_MODE=shadow` — memory/trace *observe* before they *influence*. Run a week, verify data sanity, then flip to active.
- **Remote-friendly**: every cron failure has a WeChat fallback via `~/.hey-az/inbox.json` → hey-az voice pipeline. You're never in the dark when away from the laptop.
- **Test-driven PR hardening**: every merge to main ran through adversarial review (`sandbox/outputs/REVIEW_PR*.md`) before landing.

## One-time setup to activate Google Calendar sync

```bash
cd ~/.claude
PYTHONPATH=. python3 -m hermes.calendar_sync.oauth_setup
```

Opens a browser, completes OAuth, writes `~/.hermes/google_token.json`. After that the 07:45 cron runs for real.

## Roadmap

- **v1.0**: promote shadow → active after a clean week of trace data
- **Phase 4**: enable `/skill-evolve` auto-cron using trace-driven test case mining
- **Nudge engine**: use trace signals (iters_since_skill, error clusters) to proactively suggest skill writes
