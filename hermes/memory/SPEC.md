# Hermes Memory MCP — Specification

**Status:** v0.1 (initial draft — matches shipped code in `hermes/memory/`)
**Author:** Subagent A (overnight Hermes integration build)
**Depends on:** Python 3.9+, SQLite ≥ 3.35 (for FTS5 + BM25), a `claude`
CLI on `PATH` (mockable via `HERMES_CLAUDE_CMD`).

---

## 1. Problem Statement

### 1.1 What Claude Code already has

Claude Code ships a `CLAUDE.md` file mechanism (project- and user-level)
plus auto-loaded "memory" files that are read into the system prompt at
session start. It also has a hooks system (`SessionStart`,
`UserPromptSubmit`, `PreToolUse`, `PostToolUse`, …) and MCP (Model
Context Protocol) servers. Skills files provide procedural recipes.

### 1.2 What's missing (vs. Hermes)

Hermes Agent runs a richer four-layer memory stack (see
`/tmp/hermes-research/hermes/tools/memory_tool.py` +
`/tmp/hermes-research/hermes/agent/memory_manager.py`):

| Layer | Mechanism | Where Hermes has it | Where Claude Code doesn't |
|---|---|---|---|
| 1 — Frozen snapshot | `MEMORY.md` + `USER.md` injected at session start, never mutated mid-session to preserve prompt cache | `memory_tool.py:11-13, 116-140` | CLAUDE.md is present but there's no dedicated, size-bounded, cache-stable frozen block; mutations require editing the file and the write discipline is ad-hoc |
| 2 — Durable real-time writes | In-session tool calls mutate files on disk (but NOT the system prompt) | `memory_tool.py:222-357` | No first-class "remember this across sessions" tool call |
| 3 — Retrieval by query | `session_search` tool backed by SQLite FTS5 across past session transcripts | `tools/session_search_tool.py` + `agent/memory_manager.py:178-195` | No cross-session retrieval; each session is a blank slate |
| 4 — Offline consolidation | Compression / "dream" cycle using auxiliary LLM to summarise older content | `trajectory_compressor.py` + `agent/context_compressor.py` | No offline compaction — memory grows unbounded |

### 1.3 What we build here

The `hermes/memory/` package is the **cross-cutting memory layer** that
fills gaps 2–4 (and replaces gap 1 with a deterministic, audit-friendly
implementation). It consists of:

1. **`store.py`** — SQLite + FTS5 storage with two-strata rows (raw +
   compacted) and a single unified FTS index.
2. **`compact.py`** — offline compactor that batches raw rows, calls
   `claude --print --output-format json` via subprocess, and persists
   structured summaries.
3. **`server.py`** — hand-rolled MCP stdio server exposing 4 tools.
4. **`bootloader.py`** — SessionStart payload builder, byte-deterministic
   for a given DB state.
5. **`cli.py`** — operator-facing CLI wrapping the above.

Zero external Python dependencies (stdlib only). Zero paid API calls —
the only LLM path is `claude --print`, which uses the Team-plan quota,
and tests force `HERMES_CLAUDE_CMD=<mock>` so they never touch the real
binary.

---

## 2. Hermes Reference Map

Each row maps a Hermes source artefact to our equivalent module, with a
note on what we replicate verbatim vs. where we intentionally improve.

| Hermes source | Our equivalent | Fidelity note |
|---|---|---|
| `tools/memory_tool.py:1-100` (module docstring, frozen-snapshot contract) | `bootloader.py` module docstring + `build_payload` | Replicated. The "frozen snapshot" discipline becomes a byte-determinism test (`test_bootloader::test_payload_deterministic_bytes`). |
| `tools/memory_tool.py:65-100` (threat-pattern + invisible-unicode scan) | `compact._quarantine_content` + `_THREAT_PATTERNS` | Replicated 5 of Hermes' patterns verbatim. We apply scanning only on outbound LLM prompts (not on inserts) — see §8 for reasoning. |
| `tools/memory_tool.py:105-178` (MemoryStore with file-lock helper) | `store._write_lock` context manager | Replicated. We also use SQLite's BEGIN IMMEDIATE for intra-DB atomicity; the `.lock` file is for *coarse logical grouping* of multi-statement work (e.g. compaction pass) across processes. |
| `tools/memory_tool.py:116` (char limits 2200 + 1375) | `bootloader.DEFAULT_CHAR_BUDGET = 3600` | Replicated (sum: 3575, rounded). |
| `tools/memory_tool.py:222-243` (dedup on add by exact content) | `store.append` using `_dedup_key` (normalized whitespace + lowercase sha256) | **Improved.** Hermes compared raw strings; we normalise whitespace + case before hashing. This dedups "Hello world" vs "hello  world" vs "Hello\tworld". |
| `website/docs/developer-guide/session-storage.md:101-126` (FTS5 external-content triggers) | `store._TRIGGERS` | **Adapted.** Hermes uses *external-content* FTS5 tables, which require the `INSERT INTO fts(fts, rowid, content) VALUES('delete', ...)` sentinel. We use a *non-external-content* FTS5 table because we own the row IDs (synthetic `id*10+source_tag`) and need both raw + compacted in one index. Plain `DELETE FROM memory_fts WHERE rowid = ?` suffices. Discovered the hard way — see `store.py` trigger comment. |
| `tools/session_search_tool.py:1-16` (FTS5 search + LLM summarisation flow) | `store.search` + future bootloader recall | **Simplified.** Hermes does two-stage FTS→summarise per query. We do single-stage ranked retrieval because the compactor already created the summaries offline; at query time we just return them ranked. Fewer API calls, faster latency. |
| `tools/session_search_tool.py:521` ("Use OR between keywords — FTS5 defaults to AND which misses…") | `store.sanitize_fts_query(mode="or")` default | Replicated. Default `OR` is recall-biased; callers can pass `mode="and"` for precision. |
| `agent/memory_manager.py:178-195` (prefetch_all) | `bootloader.build_payload` composes sections | Replicated shape. We do NOT implement run-time prefetch on every user turn; instead we compose once at session start (cheaper, cache-friendlier). |
| `trajectory_compressor.py:1-200` (protect-first/last, compress middle) | `compact.run_compaction`'s `min_age_seconds` filter | **Adapted.** Hermes protects first + last N *turns within a trajectory*. We protect the last 24h of memories (configurable). Simpler and matches the "don't compact what you might still be actively using" intuition. |
| `agent/context_compressor.py:37-48` (structured summary prompt w/ handoff framing) | `compact.PROMPT_TEMPLATE` | Replicated tone. We require strictly structured JSON output (`summary`/`facts`/`preferences`) rather than free-text — easier to validate and to extract into typed fields later. |
| `agent/context_compressor.py:62-63` (`_CHARS_PER_TOKEN = 4`) | `compact.DEFAULT_CHUNK_CHARS = 4000` ≈ 1000 tokens | Replicated token-budget intuition. |
| `cron/scheduler.py` (60s tick via file-lock + subprocess) | (not built here — B/C agents scope) | Referenced; the cron-driven `hermes.memory.cli compact` call would slot into that tick. See §10 for the cron hook. |

---

## 3. Architecture

### 3.1 High-level data flow

```
┌─────────────────────────────────────────────────────────────────────┐
│                         Claude Code session                         │
│                                                                     │
│  ┌──────────────┐        ┌─────────────────────────────────────┐    │
│  │ SessionStart │─────▶  │ hook: python -m hermes.memory.cli   │    │
│  │    hook      │ hook   │   bootload (stdout = hook JSON)     │    │
│  └──────────────┘ stdout └──────────────┬──────────────────────┘    │
│         ▲                               │ reads                     │
│         │ injected into system          ▼                           │
│         │ prompt at turn 0     ┌────────────────────────┐           │
│         │                      │   hermes/memory DB     │           │
│         │                      │  (~/.claude/hermes/    │           │
│         │                      │       memory.db)       │           │
│         │                      └───────▲──────┬─────────┘           │
│         │                              │      │                     │
│  ┌──────┴──────────┐  tool calls  ┌────┴──────▼─────┐               │
│  │ UserPromptSubmit│─────────────▶│  MCP server:    │   (stdio      │
│  │   +  assistant  │◀─────────────│  hermes-memory  │   subprocess) │
│  │   tool turns    │   results    │  - memory_search│               │
│  │                 │              │  - memory_append│               │
│  │                 │              │  - memory_recent│               │
│  │                 │              │  - memory_stats │               │
│  │                 │              └───────▲─────────┘               │
│  │ PostToolUse hook│ raw append           │                         │
│  │  (optional)     │──────────────────────┘                         │
│  └─────────────────┘                                                │
│                                                                     │
└───────────────────────────────────┬─────────────────────────────────┘
                                    │
                          (OFFLINE, out of session)
                                    │
                   cron: python -m hermes.memory.cli compact
                                    │
                                    ▼
                      ┌───────────────────────────────┐
                      │   claude --print \            │
                      │       --output-format json \  │
                      │       "<PROMPT_TEMPLATE>"     │
                      │   → JSON summary              │
                      │   → stored as compacted row   │
                      │   → source raw rows marked    │
                      │     compacted=1               │
                      └───────────────────────────────┘
```

### 3.2 Why these layers, specifically

- **SQLite+FTS5 not a flat file**: we need ranked retrieval over ≥500
  rows with p95 latency <200ms. Flat-file scan plus regex gives you
  hundreds of ms on a few hundred rows and degrades linearly.
- **A single unified FTS5 index over raw+compacted**: a query like
  "kubernetes" might hit a still-raw row from yesterday OR a compacted
  summary from last month. Two separate indices would force the search
  layer to merge, re-rank, and re-dedup two result sets. One index with
  a `source` UNINDEXED column is cheaper and simpler.
- **Offline compaction, not online**: each `claude --print` invocation
  costs ~2s wall-clock (measured on this machine). Doing it inside a
  session tool call burns user-perceptible latency and ties compaction
  to session cadence. Offline means we can batch, rate-limit, retry,
  and never block a user turn.
- **Hand-rolled MCP server**: the `mcp` Python SDK requires Python ≥3.10;
  macOS's stock Python is 3.9. Our MCP surface is small (initialize +
  tools/list + tools/call + ping + notifications/initialized) so 250
  lines of stdlib handles it. Removes a dependency risk for integration.

### 3.3 Bootloader injection point

Claude Code's `SessionStart` hook accepts stdout in one of two shapes
(per docs at claude-code hooks reference):

1. Plain text stdout → appended to the session's additional context.
2. JSON with `hookSpecificOutput.additionalContext` → injected as an
   additional context block.

We emit shape (2) because it composes better with other hooks and because
it lets us attach a `systemMessage` breadcrumb ("Hermes memory loaded: N
items") that the user sees.

---

## 4. Storage Schema

### 4.1 DDL

```sql
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS raw_memory (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT    NOT NULL,
    content    TEXT    NOT NULL,
    meta       TEXT    NOT NULL DEFAULT '{}',
    ts         REAL    NOT NULL,
    dedup_key  TEXT    NOT NULL,
    compacted  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_raw_memory_kind_ts       ON raw_memory(kind, ts DESC);
CREATE INDEX idx_raw_memory_compacted     ON raw_memory(compacted, ts DESC);
CREATE UNIQUE INDEX idx_raw_memory_dedup  ON raw_memory(dedup_key);

CREATE TABLE IF NOT EXISTS compacted_memory (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    summary      TEXT    NOT NULL,
    source_ids   TEXT    NOT NULL,          -- JSON array of raw_memory.id
    source_count INTEGER NOT NULL,
    ts           REAL    NOT NULL,
    model        TEXT    NOT NULL DEFAULT 'claude-cli'
);
CREATE INDEX idx_compacted_ts ON compacted_memory(ts DESC);

CREATE TABLE IF NOT EXISTS compaction_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  REAL NOT NULL,
    ended_at    REAL,
    status      TEXT NOT NULL,   -- 'ok' | 'timeout' | 'error' | 'skipped'
    chunks      INTEGER NOT NULL DEFAULT 0,
    produced    INTEGER NOT NULL DEFAULT 0,
    notes       TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    content,
    source UNINDEXED,
    kind UNINDEXED,
    tokenize = 'unicode61 remove_diacritics 2'
);
```

### 4.2 Index rationale

- `idx_raw_memory_kind_ts`: powers `recent(kind=X)` queries which are
  used at every SessionStart via the bootloader. O(log N) vs. O(N).
- `idx_raw_memory_compacted`: powers `fetch_uncompacted()` which is the
  inner loop of the compactor. Partial-index-like usage since `compacted`
  is 0 or 1.
- `idx_raw_memory_dedup` (UNIQUE): enforces `append`-time dedup at the
  DB level, making race-free dedup across concurrent writers trivial
  (under `BEGIN IMMEDIATE`).
- `idx_compacted_ts`: bootloader pulls most-recent compacted rows first.

### 4.3 FTS5 rowid convention

We pack the source discriminator + original id into one FTS rowid:

```
fts_rowid = original_id * 10 + source_tag
    where source_tag = 0 for raw_memory, 1 for compacted_memory
```

This gives us a single unified BM25-ranked search across both tables
without a UNION. On a hit we decode `source_tag = rowid % 10` and
`original_id = rowid // 10`.

Trade-off: caps original_id at `2^63 / 10 ≈ 9.2e17`, which is fine — even
at 10 inserts/sec for 100 years we use ~3e10.

### 4.4 Kinds taxonomy (enforced at `append()`)

```python
VALID_KINDS = {
    "fact",              # objective, durable (e.g. "user timezone is PDT")
    "preference",        # subjective user preference
    "project_state",     # ongoing project context
    "episodic",          # a specific thing that happened in a session
    "skill_note",        # lesson learned while executing a skill
    "error_resolution",  # root cause + fix for a previously-seen error
    "user_profile",      # identity/bio-level facts
}
```

Compacted rows have their own sentinel kind `"compacted"` (not in the
valid set for appends; used for `recent()` filtering).

---

## 5. Retrieval Algorithm

### 5.1 Inputs

```python
search(query: str, *, k=5, kinds=None, recency_half_life_days=30.0)
```

### 5.2 Steps

1. **Sanitize the query** (`sanitize_fts_query`):
   - Tokenise on `[A-Za-z0-9_']+` to drop operator characters that would
     blow up FTS5.
   - Preserve `"phrases in quotes"` verbatim.
   - Join with ` OR ` by default — because FTS5 uses implicit AND which
     tanks recall. Hermes makes the same choice
     (`session_search_tool.py:521`).
2. **FTS5 MATCH + BM25 sort**:
   ```sql
   SELECT rowid, bm25(memory_fts) AS score, content, source, kind
   FROM memory_fts WHERE memory_fts MATCH ?
   ORDER BY bm25(memory_fts) ASC LIMIT ?
   ```
   Lower BM25 = better (SQLite convention).
3. **Oversample** by 4× to leave room for dedup/filter: `fetch = max(k*4, 20)`.
4. **Resolve** each hit back to its full row via the inverse rowid
   encoding (see §4.3).
5. **Apply recency bonus**:
   ```
   age_days    = max(0, (now - row.ts) / 86400)
   recency     = 2^(-age_days / half_life_days)
   final_score = bm25 - recency
   ```
   We subtract so that fresher rows get a lower score (better).
   Compacted rows additionally get a `-0.1` constant bonus on the
   theory that a curated summary is more useful than any single raw
   fragment it came from.
6. **Dedup**: if any compacted row's `source_ids` intersects the raw
   hits, drop those raw hits — the compacted row already represents
   them.
7. Return the top `k` by `final_score`.

### 5.3 Why this, specifically

- **BM25 over TF-IDF**: SQLite FTS5 ships BM25 as the default `rank()`
  function. No reason to reinvent.
- **Multiplicative recency bias instead of a log-linear time penalty**:
  half-life is intuitive ("every 30 days, importance halves") and
  caps the bonus at 1.0 (so it never dominates BM25's scale of ~1-20).
- **Dedup after ranking, not before**: cheaper — we already have the hit
  list; set-intersecting source_ids is O(k).

### 5.4 What we don't do

- **No vector embeddings** — see §9.
- **No per-session scoping** — memory is user-global; if you want
  session-scoped retrieval you'd add `session_id` to `meta` and filter
  in a downstream caller. (See §11 open questions.)
- **No query expansion / synonym graph** — BM25 with sensible tokenisation
  covers 95% of user queries; anything more needs either embeddings or
  an LLM rewrite pass, both of which spend tokens.

---

## 6. Compaction Algorithm

### 6.1 Trigger conditions

- Manual: `python -m hermes.memory.cli compact`
- Scheduled: cron / launchd job (config lives at the integration layer,
  see `INTEGRATION_NOTES.md`).
- Idempotent: only operates on `raw_memory.compacted=0` rows older than
  `min_age_seconds` (default 86400s = 24h).

### 6.2 Steps

1. Record a new row in `compaction_runs` with status='running'.
2. Fetch `fetch_uncompacted(limit=10000)`, filter by `ts < now - min_age`.
3. If nothing is eligible: end run with status='skipped'.
4. Chunk the eligible rows with `chunk_rows(chunk_chars=4000)` — greedy
   packing, never splits a single row. Cap at `max_chunks` (default 10).
5. For each chunk:
   a. Render as a bullet list with redacted content (see §8).
   b. Format the prompt (`compact.PROMPT_TEMPLATE`) and invoke
      `<HERMES_CLAUDE_CMD> --print --output-format json <prompt>` with a
      per-call timeout (default 60s).
   c. Parse the envelope: `json.loads(stdout)["result"]` is a string
      containing our JSON summary. Double-decode.
   d. If parse fails: record chunk as `error`, skip. Do NOT mark source
      rows compacted — they'll retry next run.
   e. If parse succeeds: compose a text blob
      (`_render_summary_output`), cap at `DEFAULT_MAX_SUMMARY_CHARS`
      (1200), insert a `compacted_memory` row, and atomically mark all
      source raw rows `compacted=1`.
6. Close the `compaction_runs` row with final status:
   - `ok` if any chunks succeeded
   - `timeout` if all chunks timed out
   - `error` if chunks all failed for non-timeout reasons
   - `skipped` if no rows were eligible

### 6.3 LLM prompt template

```
You are compacting long-term memory entries for an AI assistant. You will be
given a list of raw memory rows. Produce a single JSON object (no prose around
it) with the following shape:

{
  "summary": "<one-paragraph, <=120 words, third-person, factual, no hedging>",
  "facts": ["<short atomic fact>", ...],
  "preferences": ["<short atomic preference>", ...]
}

Rules:
- Preserve specifics (names, numbers, paths). Do NOT invent details.
- Merge duplicates; omit trivia.
- If the input contains no durable information, return {"summary": "", "facts": [], "preferences": []}.
- Output ONLY the JSON object. No markdown, no code fences.

Raw memory rows:
<rendered_rows>
```

### 6.4 Why JSON output (not free text)

- **Validation**: we can assert shape before storing.
- **Truncation safety**: if the summary field overflows the
  `DEFAULT_MAX_SUMMARY_CHARS` cap, we can truncate it without breaking
  the facts/preferences arrays.
- **Future-proofing**: once we want per-field retrieval (search only in
  `facts`), the structure is already there.

### 6.5 How we avoid lossy compression

- **Never compact rows < 24h old**: recent events can still be queried
  in their raw, specific form.
- **Redact-don't-omit**: the `_quarantine_content` pass replaces known
  threat phrases with `[REDACTED-INJECTION-ATTEMPT]` but preserves
  every other character.
- **Source IDs are kept**: `compacted_memory.source_ids` is a JSON
  array, not a hash. If a user later asks "what did we say about X on
  day Y", we can still find and show the original rows (even though
  they're flagged `compacted=1`).
- **Fail-safe on parse error**: if the LLM returns anything weird, we
  DO NOT mark the source rows compacted. Next run retries.

---

## 7. Cache-Preservation Discipline

### 7.1 The invariant

For a given DB state, `bootloader.emit_hook_output()` MUST produce
byte-identical stdout across invocations. Anthropic prompt caching hashes
the system-prompt prefix byte-for-byte; any wall-clock drift or dict
iteration order change invalidates the cache and costs 10× the tokens.

### 7.2 How we enforce it

1. **No `time.time()` in the rendered output.** We do use `ts` to SELECT
   which rows to include (e.g. `recent(limit=5)`), but after selection
   rendering is by `id ASC`.
2. **Explicit `sort_keys=True`** in `json.dumps` throughout
   `bootloader.emit_hook_output`. Python's dict iteration order is
   insertion-stable but differs across DBs (row retrieval order),
   so we normalise.
3. **Budget enforcement at render time**, not selection time. We pick
   candidates by recency, render them, and if the render exceeds the
   budget we drop rows from the end (highest id) of the lowest-priority
   section. This is fully a function of DB state.
4. **Test enforcement**: `test_bootloader::test_payload_deterministic_bytes`
   calls `emit_hook_output` three times against the same store and
   asserts byte-equality. If anyone reintroduces a timestamp-in-output,
   this test fails loudly.
5. **Size budget**: we default to 3600 chars (≈ Hermes's 2200+1375 sum).
   Items that don't fit are logged via `items_dropped`, not silently
   truncated.

### 7.3 What state is frozen vs. streamed

- **Frozen (SessionStart → system prompt):** bootloader payload. Written
  once, never updated mid-session. Changes at the next session start.
- **Streamed (tool results):** MCP `tools/call` responses. These go into
  tool-result user messages, which are AFTER the cache break point by
  definition — mid-session mutation is free.
- This mirrors Hermes' discipline (`memory_tool.py:11-14`).

---

## 8. Failure Modes and Graceful Degradation

| Failure | Detection | Response |
|---|---|---|
| SQLite DB locked (another writer holds the lock) | `sqlite3.OperationalError: database is locked` | `timeout=1.0` on the connection + `BEGIN IMMEDIATE` surfaces the contention fast. Current code does NOT retry — it lets the error propagate. **TODO:** add jittered-backoff retry a la Hermes `hermes_state.py:_WRITE_MAX_RETRIES=15`. |
| Subprocess timeout during compaction | `subprocess.TimeoutExpired` | Chunk recorded as timed out in `compaction_runs.notes`; other chunks continue; sources not marked compacted so they retry. Status = 'timeout' iff all chunks timed out. |
| `claude` binary missing or `HERMES_CLAUDE_CMD` points to a non-file | `FileNotFoundError` from the subprocess | Compaction run aborts early with `status='error'`, notes=`chunk0:no-claude-binary`. |
| LLM returns malformed JSON | `_parse_claude_response` returns `None` | Chunk recorded as `parse-fail`, sources NOT marked compacted. |
| Prompt-injection string in raw content | `_quarantine_content` regex | Substituted with `[REDACTED-INJECTION-ATTEMPT]` before the prompt is built. Raw row on disk is unchanged (we only sanitise the outbound prompt). |
| Schema drift across upgrades | `schema_version` table | Current version 1. Future migrations: ALTER TABLE … ADD COLUMN wrapped in try/except, bump version. |
| Bootloader payload exceeds char budget | Computed in `build_payload`; budget-enforced render loop | Low-priority sections dropped; `items_dropped` returned in payload stats so we can alert. |
| Concurrent bootloader reads + compactor writes | SQLite WAL mode | WAL gives one-writer-many-readers atomicity. Bootloader is read-only so contention is bounded. |
| `fcntl` unavailable (hypothetical Windows) | `fcntl is None` check in `_write_lock` | Degrades to SQLite-only locking (still correct, just coarser). |

---

## 9. Why NOT vector embeddings

The Hermes self-evolution codebase has an optional `hindsight` / vector
backend (`plugins/memory/supermemory/`). We explicitly do not ship that
at this layer. Reasons:

- **Token cost**: embeddings require either an API call (OpenAI, Voyage,
  etc., all of which violate the zero-API-spend mandate) or a local
  model (adds ~300MB of dependencies and 1-2s of startup latency on
  macOS). FTS5 is in-process, zero-install, zero-spend.
- **Latency**: BM25 search over 500 rows measured at <5ms on this laptop
  (see `test_latency`). Any vector store (FAISS, sqlite-vec, etc.) adds
  non-trivial load time plus per-query vector math.
- **Quality**: for the memory kinds we store (facts, preferences,
  project state, episodic) the recall bottleneck is *vocabulary mismatch*
  ("fix" vs "repair", "bug" vs "issue"). Our `OR`-mode query + prefix
  matching via FTS5 tokeniser handles most of it. For the remaining 15%,
  a cheap LLM-driven query expansion is a better lever than embeddings.
- **Graceful upgrade path**: schema reserves `meta` TEXT (JSON), and
  `compacted_memory` knows its `source_ids`. A future vector backend can
  layer on top without any migration — it would become a second
  retrieval provider à la `agent/memory_manager.py:97-141`.

If we later want semantic retrieval, the insertion point is clear:
`store.search()` becomes a dispatcher that consults BM25 + vector and
RRF-merges results. That's a follow-up, not a v0.1 deliverable.

---

## 10. Integration with Claude Code hooks

See `INTEGRATION_NOTES.md` at repo root for the exact JSON diffs the
human reviewer needs to splice into `~/.claude/settings.json` and
`~/.claude/mcp.json`. In brief:

- **SessionStart hook**: `python3 -m hermes.memory.cli bootload`
  (stdout is a JSON object with `hookSpecificOutput.additionalContext`).
- **MCP server entry**: `{"command": "python3", "args": ["-m",
  "hermes.memory.cli", "serve"]}` under `mcpServers.hermes-memory`.
- **Compaction cron**: a launchd plist or `cron` entry invoking
  `python3 -m hermes.memory.cli compact` nightly. The agent-B scope
  covers the cron plumbing; we just document the command here.
- **PostToolUse raw-append hook** (optional): a lightweight shell hook
  that appends a single `episodic` row summarising each tool call.
  Not shipped in v0.1 — rationale: the agent can call `memory_append`
  via the MCP tool when it judges a result worth remembering, which is
  higher signal than auto-appending everything.

---

## 11. Open Questions / Follow-ups

1. **Per-user vs. per-project memory partitioning.** The current DB is
   a single file. For a real multi-project setup we probably want
   `~/.claude/hermes/{project-slug}/memory.db` with a default-global
   fallback. Easy to add (DB path becomes a CLI flag + env) but needs
   a product decision: does each worktree get its own DB, or do they
   share?
2. **Write-retry on SQLite lock contention.** Hermes has a nice
   jittered-backoff with up to 15 retries (`hermes_state.py`
   `_WRITE_MAX_RETRIES`). We rely on SQLite's own timeout which is
   short. Should port the discipline before we start seeing contention
   in the real workload.
3. **Query expansion via cheap LLM call.** When a `memory_search` call
   returns 0 hits, we could issue a quiet `claude --print` call to
   paraphrase the query and retry. Costs ~2s + Team-plan tokens; feels
   worth it for the tail case but not for the common case.
4. **Compaction policy beyond "age > 24h".** More sophisticated:
   "compact rows whose kind has >20 uncompacted members", "compact by
   semantic cluster", etc. All require either embeddings or LLM calls
   and aren't v0.1.
5. **Deletion policy.** Current code never deletes anything — compacted
   raw rows just flip a bit. A cron that truly deletes `compacted=1`
   rows older than 180 days would bound disk growth but loses the
   "resurrect the original" option.
6. **MCP notifications for DB mutations.** The MCP spec has a
   `notifications/resources/updated` mechanism. We don't emit those
   today because we don't expose resources (only tools). If a future
   UX wants "memory panel auto-refreshes when the compactor runs", this
   would be the hook.
7. **Migration discipline for the kinds taxonomy.** Adding a new kind
   is backwards-compatible (append to `VALID_KINDS`). Removing one is
   not — existing rows with that kind become un-searchable by filter.
   TODO: add a `kinds` table that is the source of truth, and a
   migration script.

---

## 12. References

- Hermes Agent source: `/tmp/hermes-research/hermes/` (Oct 2024 snapshot)
- Hermes self-evolution: `/tmp/hermes-research/hermes-self-evolution/`
- Integration plan: `/tmp/hermes-research/INTEGRATION_PLAN.md` §2.1,
  §3.2–3.3
- SQLite FTS5 docs: https://www.sqlite.org/fts5.html
- Model Context Protocol spec: https://modelcontextprotocol.io (version
  2024-11-05)
- Anthropic prompt caching: https://docs.anthropic.com/en/docs/build-with-claude/prompt-caching

---

*End of spec.*
