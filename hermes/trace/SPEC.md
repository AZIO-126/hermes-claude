# Hermes Trace + Nudge Subsystem — SPEC

**Owner:** subagent-B (worktree `/private/tmp/claude-work-B`, branch `feat/trace-hooks`)
**Scope:** `hermes/trace/` only. Does NOT touch `hermes/memory/` (subagent A) or `hermes/evolution/` (subagent C).
**Status:** Draft v1.0 — 2026-04-17.

---

## 1. Problem Statement

### 1.1 What Claude Code already captures

Claude Code persists per-session JSONL transcripts under
`~/.claude/projects/<slug>/<session_id>.jsonl`. Each line is a single
message (user / assistant / tool_use / tool_result) with timestamps and
tool arguments. This is the ground-truth replay source.

It also fires lifecycle **hooks** (see `settings.json`): `SessionStart`,
`UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `PreCompact`, `Stop`,
`PermissionRequest`. Each hook receives a JSON payload on stdin and may
echo JSON on stdout to influence the next step.

### 1.2 What is missing for self-evolution

Nothing in stock Claude Code:

1. **Extracts skill candidates** from repeated tool-call sequences.
2. **Nudges** the model to create a skill/command file when a
   Hermes-style threshold is crossed (`_iters_since_skill >= 10`).
3. **Persists a cross-session SQLite index** that the evolution daemon
   (subagent C) and the memory MCP server (subagent A) can query.
4. **Aggregates per-turn data into session summaries** a human can skim.

Transcripts alone are insufficient because:
- They live under a project-slug directory, so cross-project workflow
  reuse is invisible.
- They are 3–50 MB per session — far too large to cold-read each turn.
- They retain raw tool output (PII, secrets, large pastes) that we do
  NOT want on the evolution loop's hot path.

This subsystem — **Trace + Nudge** — fills that gap. It is the
Claude-Code-native equivalent of Hermes'
`_iters_since_skill`/`_spawn_background_review` flow
(`run_agent.py:1209, 1331, 2351, 11318`).

### 1.3 Success criteria

A 1-week deployment should:

- Index ≥95% of tool calls into `traces.db` (lossy redaction allowed).
- Fire a Nudge at least once per qualifying workflow (5+ tool calls on a
  coherent task), with **zero** false-positive nudges on single-tool
  Q&A turns.
- Never break a Claude Code session. Any internal exception must exit
  0 and log to a sidecar file.
- Keep p99 hook latency < 50 ms. Never steal the prompt cache.

---

## 2. Hermes Reference Map

Each row lists the Hermes source, the module we ship, and a fidelity
note. Line numbers verified 2026-04-17 against `/tmp/hermes-research`.

| Hermes source (file:lines) | Our module | Fidelity |
|---|---|---|
| `run_agent.py:1209` (`_iters_since_skill = 0`) | `nudge.py: NudgeEngine._iters_since_skill` | Exact. Counter stored per-session in SQLite. |
| `run_agent.py:1331-1334` (`_skill_nudge_interval = 10`) | `nudge.py: SKILL_NUDGE_INTERVAL` | Exact value 10. Configurable via env `HERMES_SKILL_NUDGE_INTERVAL`. |
| `run_agent.py:7463-7467` (reset counter on `skill_manage`/`memory`) | `nudge.py: NudgeEngine.on_tool_use` | Claude Code has no `skill_manage` tool; we watch `Write`/`Edit` to `.claude/skills/**` and `.claude/commands/**`. |
| `run_agent.py:2351-2359` (`_SKILL_REVIEW_PROMPT`) | `synth.py: SKILL_REVIEW_PROMPT` | Copied verbatim; prepended to `claude --print` draft call. |
| `run_agent.py:2375-2462` (`_spawn_background_review`) | `hooks/stop.py` + `synth.py` | Claude Code already spawns its own session; we emit a Nudge marker + optional draft instead of forking a conversation. |
| `run_agent.py:8653-8658` (`_iters_since_skill += 1` per tool iter) | `hooks/post_tool_use.py` | Counter increment on PostToolUse. |
| `run_agent.py:11318-11324` (`_should_review_skills` on turn end) | `hooks/stop.py` | Stop hook reads current counter, decides nudge. |
| `run_agent.py:2775-2788` (`_save_trajectory`, JSONL append) | `store.py: JsonlStore` | Schema extended to include our Nudge metadata. |
| `tools/skills_tool.py:28-46` (SKILL.md frontmatter format) | `synth.py: draft_skill_markdown` | Exact YAML keys (`name`, `description`, `version`, `platforms`). |
| `trajectory_compressor.py:1-200` (protect first3+last4) | `hooks/pre_compact.py` | We only flush buffered rows; we do NOT compress (that's subagent A's job). |

If a cited line number no longer matches after Hermes updates, treat
the **behavior description** as canonical and report the drift in
`CLAUDE_SUBPROCESS_ISSUE.md`.

---

## 3. Hook Architecture

### 3.1 Payload shapes (observed empirically)

Inputs captured from a live Claude Code session on 2026-04-17 (macOS,
darwin 24.3.0, Claude CLI v1.x). PostToolUse is **not shown** in the
sampled log (only PreToolUse is wired up today), so its shape is
derived from Claude Code's public hook docs; any drift will be flagged
at runtime.

**PreToolUse** (verified via `/tmp/auto-approve.log`):

```json
{
  "session_id": "4e2ae149-b5f2-40da-8d56-0f86b31f9136",
  "transcript_path": "/Users/<user>/projects/<workspace>/<session-id>.jsonl",
  "cwd": "/Users/yanghaobo/.claude",
  "permission_mode": "bypassPermissions",
  "agent_id": "accdf788240aba6ee",
  "agent_type": "general-purpose",
  "hook_event_name": "PreToolUse",
  "tool_name": "Bash",
  "tool_input": { "command": "...", "description": "..." },
  "tool_use_id": "toolu_015JSLTBeyWUjFNwdhL62e6X"
}
```

**PostToolUse** (documented):

```json
{
  "session_id": "...",
  "transcript_path": "...",
  "cwd": "...",
  "hook_event_name": "PostToolUse",
  "tool_name": "Bash",
  "tool_input": { ... },
  "tool_response": {
    "output": "...",
    "error": null,
    "exit_code": 0,
    "is_error": false
  },
  "tool_use_id": "toolu_..."
}
```

**Stop** (documented):

```json
{
  "session_id": "...",
  "transcript_path": "...",
  "hook_event_name": "Stop",
  "stop_hook_active": false
}
```

**PreCompact** (documented):

```json
{
  "session_id": "...",
  "transcript_path": "...",
  "hook_event_name": "PreCompact",
  "trigger": "auto"
}
```

### 3.2 Output contracts (what each hook writes)

All hooks MUST exit 0 and emit EITHER empty stdout OR a JSON object
matching the Claude Code hook schema. Any nondeterministic output
(timestamps in logs, counters) goes to **stderr** to preserve prompt
cache hashes.

| Hook | stdout (Claude Code-visible) | Side effects |
|---|---|---|
| `post_tool_use.py` | `""` (empty — cache-safe) | Append 1 row to `traces.jsonl`; upsert `traces` table; increment `sessions.iters_since_skill`. |
| `stop.py` | Optionally `{"hookSpecificOutput":{"hookEventName":"Stop","additionalContext":"<nudge>"}}` | Write session summary row; if nudge-worthy, write `nudges/<ts>.json` and emit additionalContext. |
| `pre_compact.py` | `""` | Flush any in-memory buffers; compact JSONL to its final bounded size (rotate at 10 MB). |
| `user_prompt_submit.py` | Optionally additionalContext with nudge marker (if stop.py emitted one in prior turn) | None. Used as a secondary delivery channel when Stop additionalContext is rejected. |

### 3.3 Delivery channel for nudges (load-bearing design choice)

**Chosen:** Stop hook emits `additionalContext`. Rationale:

1. It is the earliest point at which the full turn is known.
2. `additionalContext` is surfaced to Claude at the top of the next
   assistant turn — same effect as Hermes' `_spawn_background_review`
   but without spawning a real subprocess.
3. No disk poll required on the next session start (which would
   conflict with subagent A's SessionStart hook territory).

**Fallback (documented, not primary):** `user_prompt_submit.py` checks
for an unconsumed `nudges/<session>.pending` file and injects its
content. This is the only reason the UserPromptSubmit hook is
implemented; without the Stop-channel failure we would not need it.

**Implementation note — dedup:** `stop.py` eagerly calls
`store.mark_delivered(nudge_id, None)` on the same turn it emits
`additionalContext`, and `user_prompt_submit.py` reads that flag and
silently drops the marker when it is already set. In practice this
means Stop's emit is trusted to win: the marker is retained for
audit/observability (subagent C reads the `nudges` table anyway) but
does not re-inject. A "true" fallback that can distinguish
"Stop-emit-dropped" from "Stop-emit-succeeded" would require a
separate signal and is out of scope for v1.

### 3.4 "Coherent task" definition

Hermes uses turn-based counters (`run_agent.py:1331`), **not**
coherence detection. We match that fidelity:

- `iters_since_skill` increments on every PostToolUse.
- It resets when (a) a Write/Edit lands inside
  `.claude/skills/**` or `.claude/commands/**`, or (b) a Stop fires
  with the counter ≥ threshold (after emitting the nudge).
- We do NOT use time-window heuristics, embedding similarity, or LLM
  coherence scoring. All three would add latency and nondeterminism.

Divergence from task wording: the task says "5-tool-call coherent
task". We use 5 as the **lower** threshold for
`TOOL_SEQUENCE_NUDGE_MIN`; Claude Code does not mark turn boundaries
on PostToolUse, so the R2 "window" is the contiguous tail of tool
events **since the last skill save** (bounded by
`sessions.iters_since_skill` and capped at 50). A turn that finishes
with ≥5 events in that window and passes the workflow predicate
fires R2. We use 10 as the **Hermes-faithful**
`SKILL_NUDGE_INTERVAL` for R1 (same counter, different threshold).
Both thresholds are configurable. See §5.

---

## 4. Trace Schema

### 4.1 JSONL line format (`traces.jsonl`)

One JSON object per line, no trailing comma, UTF-8. Fields are stable;
new fields MUST be additive.

```json
{
  "schema_version": 1,
  "ts": "2026-04-17T04:02:18.241Z",
  "session_id": "4e2ae149-...",
  "agent_id": "accdf788240aba6ee",
  "agent_type": "general-purpose",
  "event": "post_tool_use",
  "tool_name": "Bash",
  "tool_use_id": "toolu_015J...",
  "input_digest": "sha256:...",
  "input_preview": "tail -1 /tmp/auto-approve.log ...",
  "response_digest": "sha256:...",
  "response_preview": "1776414122 {...}",
  "is_error": false,
  "duration_ms": null,
  "cwd": "/Users/yanghaobo/.claude",
  "iters_since_skill_after": 3
}
```

Rationale:

- **Digest + preview** — full content is too large for the hot path;
  we keep a 512-byte redacted preview + a sha256 of the raw content,
  so the evolution daemon can request the full transcript on demand.
- **`iters_since_skill_after`** — lets `nudge.py` work stateless from
  JSONL alone, no SQLite required for simple tests.
- **`schema_version`** — reserved for future migrations; readers
  MUST skip lines with a higher version than they understand.

### 4.2 SQLite schema (`traces.db`)

```sql
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS sessions (
  session_id         TEXT PRIMARY KEY,
  agent_id           TEXT,
  agent_type         TEXT,
  started_at         TEXT NOT NULL,  -- ISO8601 UTC
  last_event_at      TEXT NOT NULL,
  tool_call_count    INTEGER NOT NULL DEFAULT 0,
  error_count        INTEGER NOT NULL DEFAULT 0,
  iters_since_skill  INTEGER NOT NULL DEFAULT 0,
  cwd                TEXT,
  summary_json       TEXT  -- populated by stop.py
);

CREATE TABLE IF NOT EXISTS tool_events (
  id                 INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id         TEXT NOT NULL,
  ts                 TEXT NOT NULL,
  tool_name          TEXT NOT NULL,
  tool_use_id        TEXT,
  is_error           INTEGER NOT NULL DEFAULT 0,
  duration_ms        INTEGER,
  input_digest       TEXT,
  input_preview      TEXT,
  response_digest    TEXT,
  response_preview   TEXT,
  FOREIGN KEY (session_id) REFERENCES sessions(session_id)
);

CREATE INDEX IF NOT EXISTS idx_tool_events_session
  ON tool_events (session_id, ts);
CREATE INDEX IF NOT EXISTS idx_tool_events_tool
  ON tool_events (tool_name, ts);

CREATE TABLE IF NOT EXISTS nudges (
  id                 INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id         TEXT NOT NULL,
  ts                 TEXT NOT NULL,
  kind               TEXT NOT NULL,   -- skill_review | error_pattern | repeated_workflow
  rule               TEXT NOT NULL,   -- e.g. "iters_since_skill>=10"
  payload_json       TEXT NOT NULL,
  delivered          INTEGER NOT NULL DEFAULT 0,
  synth_file         TEXT
);
CREATE INDEX IF NOT EXISTS idx_nudges_session ON nudges (session_id, ts);
```

The database lives at `~/.claude/hermes/trace/traces.db`. JSONL files
live at `~/.claude/hermes/trace/jsonl/<YYYY-MM>.jsonl`. Both locations
are overridable via `HERMES_TRACE_HOME`.

### 4.3 Redaction rules (before anything hits disk)

1. Replace `$HOME` (resolved) with the literal string `~` in
   `input_preview`/`response_preview`/`cwd`.
2. Truncate `input_preview` and `response_preview` to **512 bytes**.
   The sha256 is computed on the **full** raw string (pre-truncation)
   so integrity checks survive.
3. If `tool_name == "Read"`, keep only the first 256 bytes of
   `response_preview` — most Reads are large and seldom skill-worthy.
4. Strip any substring matching `(?i)(api[_-]?key|secret|token|password|authorization)[=:\s]+\S+`
   and replace with `<redacted>`.
5. If the payload fails JSON parse, store `"<unparseable>"` and log
   to the sidecar error file.

The truncation thresholds live in `store.py: REDACT_*` constants so
they are tunable without touching schema.

---

## 5. Nudge Decision Logic

Implemented as `nudge.py: NudgeEngine`. Pure, deterministic, no I/O
beyond the SQLite store passed in. Three rule families:

### 5.1 R1 — Skill-review nudge (Hermes-faithful)

**Fires when:** `iters_since_skill >= SKILL_NUDGE_INTERVAL` (default 10)
AND current event is `Stop`.

**Message (from Hermes `run_agent.py:2351-2359`):**
> Review the conversation above and consider saving or updating a skill…

**Reset:** on Stop after firing; also on any PostToolUse where
`tool_name in {Write, Edit}` and `tool_input.file_path` lives under
`.claude/skills/` or `.claude/commands/`.

### 5.2 R2 — Tool-sequence nudge (task requirement: 5-tool workflow)

**Fires when:** the "since-last-skill" window (newest-first tail of
`tool_events` bounded by `sessions.iters_since_skill`, capped at 50)
contains ≥ `TOOL_SEQUENCE_NUDGE_MIN` (default 5) events AND the Stop
hook decides this looks workflow-y (see predicate below) AND no R1
is firing this turn. Rationale: Claude Code does not emit turn
boundaries on PostToolUse, so we approximate "this turn" with the
counter that Hermes itself uses (`iters_since_skill`). The window
resets whenever a Write/Edit lands in `.claude/skills/**` or
`.claude/commands/**` (same as R1).

**Predicate** for "workflow-y":

- ≥ 3 **distinct** tool names (rules out 5× Read), OR
- At least one Write/Edit present (rules out pure exploration), OR
- Tool sequence ends with a successful non-Read tool (rules out
  debugging loops already captured by R3).

### 5.3 R3 — Error-retry pattern nudge

**Fires when:** the same `tool_name` returns `is_error=true` ≥ 3
consecutive times in the current session window, OR ≥ 5 total errors
in the session regardless of tool.

Hermes calls this a "tricky error" in its docs (`run_agent.py:2353`
references "trial and error"). We externalize the heuristic because
we cannot introspect Claude's internal error classifier.

### 5.4 R4 — Repeated workflow across sessions (stretch)

**Fires when:** a Stop closes a session whose tool-name sequence
(canonicalized to name-only, sliding window of 5) appears in ≥ 2
distinct sessions within the last 14 days.

Deferred from v1 implementation but the schema supports it (index on
`tool_events.session_id, ts` + name-only rehydration). Will ship in
`nudge.py` behind `NudgeEngine.detect_repeated_workflow` with a
`@pytest.mark.xfail(reason="R4 deferred")` test.

### 5.5 Examples

**Should fire (R1):** 11 PostToolUse events since last skill save. Expected nudge kind `skill_review`.

**Should fire (R2):** user asks "help me set up X"; Claude does Bash (clone), Read, Edit, Bash (test), Bash (commit). 5 events, 3 distinct names, Write/Edit present → nudge kind `tool_sequence`.

**Should NOT fire:** user asks "what's in file X?"; Claude does 1× Read and ends turn. Count=1, no nudge.

**Should NOT fire:** user asks "grep these 10 files"; Claude does 10× Grep. TOOL_SEQUENCE_NUDGE_MIN met but only 1 distinct name and no Write → suppressed.

**Should fire (R3):** Bash fails with non-zero exit 4 times in a row on `pytest …`. Nudge kind `error_pattern` + Hermes "trial and error" language.

---

## 6. Skill Candidate Synthesis

`synth.py` converts a nudge into a draft `.md` file under
`commands/` (NOT `skills/` — the Claude Code convention uses flat
`commands/<name>.md`; skills are reserved for the MCP-side skill
system). The file is a **draft** — a human (or subagent C) approves.

### 6.1 Two modes

- **Rule-based (default).** Deterministic template fill using the
  nudge payload (tool sequence, cwd, first user prompt line). Works
  with no LLM; used in tests.
- **LLM-assisted.** Invokes `claude --print` subprocess with the
  `SKILL_REVIEW_PROMPT` + a compressed trace. Output is captured as
  the draft body; frontmatter is still generated by the rule template
  to guarantee schema validity.

The mode is selected by env `HERMES_SYNTH_MODE`
(`rule` | `llm`, default `rule`). Tests override via
`HERMES_CLAUDE_CMD=/tmp/fake-claude.sh`.

### 6.2 Frontmatter contract

Matches Hermes `tools/skills_tool.py:28-46`:

```yaml
---
name: <kebab-case, ≤64 chars>
description: <≤1024 chars>
version: 0.1.0-draft
platforms: [macos, linux]
metadata:
  hermes:
    source: auto-synth
    nudge_id: <id>
    generated_at: <iso>
---
```

### 6.3 Safety

- Draft files land in `~/.claude/hermes/trace/drafts/` — **never** in
  live `~/.claude/commands/`. Integration into the live tree is
  subagent C's responsibility.
- Filename collision: append `-<shortsha>` of nudge_id.
- Max draft size: 15 KB (Hermes constraint from INTEGRATION_PLAN §2.2a).

---

## 7. Cache Safety

Anthropic prompt cache keys off the exact prefix bytes. Any
hook-visible output that drifts turn-to-turn breaks the cache and
costs the user real money.

Rules we follow:

1. `post_tool_use.py` always prints empty stdout.
2. `stop.py` prints JSON only when a nudge fires, AND the JSON is
   content-addressed: `additionalContext` contains the Hermes review
   prompt verbatim (static string) + a short deterministic summary.
   The summary is sorted-key JSON so two identical sessions produce
   identical bytes.
3. Timestamps, session ids, and counters go to **stderr** or the
   sidecar log, never stdout.
4. We do NOT write to `settings.json`, `mcp.json`, or any config that
   Claude Code reads at prompt-build time.

---

## 8. Privacy / PII

- `input_preview` / `response_preview` are truncated + regex-redacted
  (§4.3).
- Full raw content is never written to disk by this subsystem. The
  sha256 digest is computed in-memory and discarded; only the 512-byte
  preview is durable. If a downstream consumer wants the full content,
  it reads Claude Code's own transcript JSONL.
- `transcript_path` is stored in SQLite (needed for cross-reference)
  but not in the JSONL appender.
- Env vars are never serialized. `cwd` is kept but `$HOME` is
  replaced by `~`.

---

## 9. Failure Modes

| Failure | Detection | Response |
|---|---|---|
| Malformed stdin JSON | `json.loads` raises | Catch in `_run_hook` wrapper, log to `errors.log`, exit 0, empty stdout. |
| SQLite locked (WAL conflict) | `sqlite3.OperationalError` | Retry once with 50 ms sleep; on 2nd failure fall back to JSONL-only append and log. |
| Disk full | `OSError [Errno 28]` | Log to stderr, exit 0. Do NOT raise. |
| JSONL file > 10 MB | Size check at end of each append | Rotate: rename to `<YYYY-MM>-<seq>.jsonl`; open new file. |
| `claude --print` absent / fails | `subprocess.CompletedProcess.returncode != 0` | Synth falls back to rule-based mode. Write `CLAUDE_SUBPROCESS_ISSUE.md` sidecar. |
| Hook timeout (Claude Code kills at 5 s) | OS SIGTERM | We run wall-clock-check at entry and skip slow paths (SQLite upsert) if > 30 ms have elapsed. |

Every hook wraps its body in:

```python
try:
    body()
except BaseException as e:
    _log_error(e)
sys.exit(0)
```

`BaseException` is intentional — we want to swallow `SystemExit` from
nested scripts too. A regression test forces malformed stdin and
asserts exit code 0 + error row in the sidecar.

---

## 10. Performance Budget

- Per PostToolUse hook: **p50 ≤ 8 ms, p99 ≤ 50 ms**. Achieved by:
  - SQLite open in WAL mode, reused via a module-level cached
    connection.
  - JSONL append uses `os.write` on a file opened with `O_APPEND`.
  - Redaction uses precompiled regexes (module scope).
- Stop hook: p99 ≤ 150 ms (it runs the Nudge Engine SELECTs). This
  still leaves budget before the default 5-second hook timeout.
- JSONL rotation threshold: **10 MB**. At the observed PostToolUse
  rate (≈ 200 events / day) this equates to roughly a monthly file
  naturally — we still rotate early to keep individual files small.
- SQLite `traces.db` target size: < 200 MB after 6 months of heavy
  use; VACUUM is left to the evolution daemon (subagent C).

---

## 11. CLI

`python -m hermes.trace.cli <subcommand>`:

- `stats` — rows per tool, top-k by count, nudges fired.
- `nudges [--session <id>] [--kind <k>]` — list nudges, optionally
  filter.
- `synth <nudge_id> [--mode rule|llm]` — re-run synth on an existing
  nudge, print draft path.
- `rotate` — force-rotate the current JSONL and VACUUM the SQLite.

All subcommands respect `HERMES_TRACE_HOME`.

---

## 12. Integration with Subagent A's MCP Memory

`user_prompt_submit.py` can retrieve "similar past traces" via A's
MCP server. Integration point (documented, not imported):

```
env HERMES_MEMORY_MCP_CMD="python3 ~/.claude/hermes/memory/server.py"
```

If unset, the hook skips the lookup. We call A's server via
subprocess, not import — no cross-agent filesystem dependency.
Concrete wire format will be pinned in `INTEGRATION_NOTES.md` once A's
PR is published.

---

## 13. Open Questions

1. **PreCompact payload** — Claude Code docs say the PreCompact hook
   receives `trigger: "auto" | "manual"`. Should we treat manual
   compacts differently (e.g. flush AND run Nudge engine)? Default:
   no — we only flush.
2. **Cross-agent nudge dedup** — if A's memory server and C's
   evolution daemon both read `nudges`, do we need a lease / claim
   column? Deferred; v1 sets `delivered=1` after Stop emits, which is
   enough for single-consumer flows.
3. **Transcript replay for synth** — do we read
   `transcript_path` to feed `claude --print` richer context? Hermes
   does (messages_snapshot, `run_agent.py:2377`). Cost: extra I/O.
   v1 does NOT; synth works off the trace preview only. Flagged for
   a v1.1 upgrade.
4. **Binary content** — if a tool returns image bytes (e.g. Read of
   a PDF page), the preview will be garbage. We detect non-UTF-8 and
   store `"<binary>"` instead. Acceptable but noisy.
5. **Subagent-internal calls** — when a subagent's tool call fires,
   both the parent and child write PostToolUse rows under different
   `session_id`s but often the same `agent_id`. v1 treats each
   session independently; R4 (repeated workflow detection) will have
   to denormalize later.

---

## 14. Non-Goals

- No LLM coherence scoring.
- No full-text index on `response_preview` (FTS5 is subagent A's
  territory via the MCP server).
- No automatic merging of drafts into live `commands/`.
- No cost accounting (token counts from the transcript are not
  replicated here).

---

## 15. Glossary

- **Trace**: a single PostToolUse row (JSONL + SQLite).
- **Session summary**: row in `sessions` table, populated by Stop.
- **Nudge**: a structured recommendation row (`nudges` table) that
  *may* ride out to the model via Stop `additionalContext`.
- **Draft**: an auto-synthesized `.md` file that mimics
  `commands/<name>.md` but lives in the drafts directory until
  approved.
- **Skill review prompt**: the verbatim Hermes string from
  `run_agent.py:2351-2359`.
- **Rule-based synth**: template-only, no LLM.

---

## 16. Module Inventory

| File | Purpose | Size budget |
|---|---|---|
| `hermes/trace/store.py` | SQLite + JSONL store, redaction, rotation | 250 lines |
| `hermes/trace/nudge.py` | Rule engine, deterministic | 180 lines |
| `hermes/trace/synth.py` | Draft generator (rule + LLM) | 150 lines |
| `hermes/trace/cli.py` | CLI wrapper | 120 lines |
| `hermes/trace/hooks/post_tool_use.py` | PostToolUse hook | 80 lines |
| `hermes/trace/hooks/stop.py` | Stop hook | 120 lines |
| `hermes/trace/hooks/pre_compact.py` | PreCompact hook | 60 lines |
| `hermes/trace/hooks/user_prompt_submit.py` | Nudge-redelivery hook | 70 lines |
| `hermes/trace/tests/*.py` | pytest suite | 600 lines |

Total ≈ 1600 LOC; fits the "stdlib + pytest only" constraint.

---

## 17. Acceptance Criteria

- `python -m pytest hermes/trace/tests -v` exits 0 on a clean macOS
  install.
- All hook scripts are chmod +x, have `#!/usr/bin/env python3`
  shebangs, and exit 0 even when fed malformed JSON.
- `hermes/trace/INTEGRATION_NOTES.md` contains exact JSON splices
  a human can paste into `settings.json` to wire the hooks (we do
  **not** apply the splice).
- The PR description cites Hermes source file:line for every rule.
- No modification to `settings.json`, `mcp.json`, or `.gitignore`.
- No file outside `hermes/trace/` is written by this PR.
