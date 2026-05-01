# feat: Hermes-equivalent Trace + Nudge (PostToolUse, rule-based skill creation)

## What

Ports Hermes' `_iters_since_skill` nudge loop (run_agent.py:1209, 1331,
11318) to Claude Code's native hook pipeline. The subsystem runs
entirely inside `hermes/trace/`:

- **PostToolUse** — append to JSONL, upsert SQLite row, increment
  `iters_since_skill`, reset when a Write/Edit lands in
  `.claude/skills/**` or `.claude/commands/**`.
- **Stop** — roll up session summary, run `NudgeEngine.decide_on_stop`,
  emit `additionalContext` with the Hermes review prompt verbatim
  (run_agent.py:2351-2359).
- **PreCompact** — rotate JSONL, close DB.
- **UserPromptSubmit** — fallback redelivery of a pending nudge *only*
  when the referenced `nudges` row is still `delivered=0` (dedup vs
  Stop's emit). Optional similar-trace lookup via subagent A's MCP
  server when `HERMES_MEMORY_MCP_CMD` is set.

The **synthesizer** writes draft `commands/<name>.md` files under
`drafts/`. Rule mode is the default (pure template fill, no
subprocess). LLM mode shells out to `claude --print`; tests swap in a
fake via `HERMES_CLAUDE_CMD`.

## Why

Matches Hermes' "nudge model to save skill every N iters" loop inside
Claude Code without requiring Hermes' own harness. Builds the data
spine Subagent C needs to propose evolution PRs.

## Rules implemented

| Rule | Kind | Trigger |
|------|------|---------|
| R1 | `skill_review` | `sessions.iters_since_skill >= HERMES_SKILL_NUDGE_INTERVAL` (default 10) |
| R2 | `tool_sequence` | since-last-skill window has ≥5 events, ≥3 distinct names, Write/Edit present, last non-Read success |
| R3 | `error_pattern` | ≥3 consecutive errors OR ≥5 total in session |
| R4 | deferred | cross-session repetition; `@pytest.mark.xfail` placeholder |

## Cache & privacy safety (SPEC §7 / §8)

- PostToolUse writes **empty stdout** so the prompt cache is untouched.
- Stop emits deterministic JSON (sorted keys, verbatim review prompt +
  sorted-key payload summary).
- Redaction replaces `$HOME → ~`, strips common secret patterns and
  `Authorization: Bearer ...` headers, truncates previews to
  `HERMES_REDACT_PREVIEW_BYTES` (default 512).
- Hooks never raise: `_runner.run_hook` catches `BaseException` and
  always exits 0, logging to a sidecar `errors.log`.

## Contract for other subagents

- **A (`hermes/memory/`)** — invoked via subprocess in
  `user_prompt_submit.py` when `HERMES_MEMORY_MCP_CMD` is set; no
  Python import coupling.
- **C (`hermes/evolution/`)** — reads `nudges` table +
  `$HERMES_TRACE_HOME/drafts/`. Schema is stable; see SPEC §4.2.

## Tests

```
43 passed, 1 xfailed in 3.09s
```

Covers unit (store, nudge, synth, hook subprocesses) + three
end-to-end regression scenarios including crash containment (a
corrupted DB still exits 0).

## Manual integration (NOT applied here)

This PR touches `hermes/trace/**` and `INTEGRATION_NOTES.md` only. It
does **not** modify `settings.json`, `mcp.json`, or `.gitignore`. The
exact JSON splice for the hooks block is in `INTEGRATION_NOTES.md` §1.

## Back-out

Remove the four hook entries from `settings.json` after merging. No DB
migration or file cleanup required — the trace directory is
self-contained under `HERMES_TRACE_HOME` (default
`~/.claude/hermes/trace/`).

## Test plan

- [x] `python -m pytest hermes/trace/tests -v` — 43 pass + 1 xfail
- [x] Malformed stdin: `echo not-json | python3 hermes/trace/hooks/post_tool_use.py; echo $?` → 0
- [x] Stop with empty state: exits 0 with no output
- [ ] After manual settings.json splice in a real session: verify DB
      rows appear under `$HERMES_TRACE_HOME` and a nudge fires after
      10 tool calls without a skill save

Hermes references touched: run_agent.py lines 1209, 1331, 2351-2359,
11318; tools/skills_tool.py:28-46.
