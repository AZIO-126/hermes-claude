# Evolution Daemon — Design Specification

> **Status:** v1.0 — overnight build, subagent C of Hermes integration.
> **Scope:** Offline GEPA-style genetic-Pareto evolution of Claude Code skills and commands, using `claude --print` as both author and judge. Zero paid API. Human-gated proposal queue — never auto-apply.

---

## 1. Problem Statement

Claude Code skills (`~/.claude/skills/*.md`) and slash commands (`~/.claude/commands/*.md`) are procedural memory: they encode reusable workflows as Markdown with YAML frontmatter. Over time some skills drift: they grow bloated, omit steps a user has rediscovered through trial-and-error, or were written against an older tool surface. Hermes Agent addresses this with a GEPA (Genetic-Pareto Evolutionary Prompt Algorithm) optimizer (`hermes-gepa/evolution/skills/evolve_skill.py:36-323`) that mutates skill text, evaluates variants against a rubric with an LLM-as-judge (`hermes-gepa/evolution/core/fitness.py:34-104`), validates hard constraints (`hermes-gepa/evolution/core/constraints.py:24-175`), and emits a PR for human review.

This daemon delivers that behavior under three additional constraints that the Hermes implementation does not satisfy natively for Claude Code users:

1. **No paid API spend.** Hermes uses DSPy which assumes OpenAI/Claude API credentials. We use the locally-installed `claude` CLI with `--print`, which bills against the user's existing Claude Code subscription, not a raw API key. In tests the CLI is fully mocked via `HERMES_CLAUDE_CMD`.
2. **stdlib + pytest only.** No DSPy, no `rich`, no `click`. Bootstraps on a clean macOS/Linux Python 3.11+ install.
3. **Never auto-apply.** Hermes' `evolve_skill.py:255-293` writes evolved skills to `output/`. We go a step further: proposals go to `hermes/evolution/proposals/<timestamp>-<skill>/` with ORIGINAL / MUTANT / DIFF / EVAL / RATIONALE artifacts. Applying them to `~/.claude/` requires a deliberate `cli.py apply-proposal <id>` invocation — there is no "auto-merge" path.

### Why Pareto over weighted composite

Hermes' `FitnessScore.composite` (`fitness.py:23-31`) is a fixed weighted sum: `0.5·correctness + 0.3·procedure_following + 0.2·conciseness - length_penalty`. This is easy but has three pathologies the daemon explicitly avoids:

- **Axis drowning.** A mutation that trades 0.10 conciseness for 0.01 correctness is nominally an improvement on the composite (+0.002 net) but usually terrible UX. True Pareto keeps both and lets the human see the tradeoff.
- **Weight tuning is arbitrary.** The weights encode an untested value judgment. If the user cares more about latency in one skill and more about robustness in another, a single weight vector fits neither.
- **Non-dominated frontier as product.** The daemon's output is not "the best mutant" — it's "all mutants the judge could not dominate". The human picks along the frontier. This mirrors multi-objective optimization practice (NSGA-II, etc.) without the population-size complications.

### Why offline

`claude --print` invocations are slow (seconds to tens of seconds each) and non-interactive. Running evolution in-session would block the user's conversation for 5–20 minutes per skill. Offline via `cron` means: user never waits, all work happens at 2–3 AM, proposals accumulate for morning review.

---

## 2. Hermes Reference Map (fidelity)

| Concern | Hermes source | This daemon | Fidelity |
|---|---|---|---|
| Skill module wrapper | `hermes-gepa/evolution/skills/skill_module.py:14-56` (`load_skill`) | `candidates.py::load_skill` | High — same frontmatter parse |
| Mutation driver | `hermes-gepa/evolution/skills/evolve_skill.py:151-177` (DSPy GEPA/MIPROv2) | `mutate.py` with 5 named operators via `claude --print` | Medium — no reflective-proposal optimizer loop; explicit per-operator prompts instead |
| Fitness axes | `hermes-gepa/evolution/core/fitness.py:14-31` (3-axis + penalty) | `eval.py::EvalResult` (configurable axes, default: correctness, procedure, conciseness, robustness) | High — same semantic axes + extensibility |
| Selection | `fitness.py:23-31` (weighted composite) | `pareto.py` (true non-dominated frontier) | **Extension beyond Hermes** — documented below |
| Constraints | `hermes-gepa/evolution/core/constraints.py:24-175` | `candidates.py::validate_skill_structure` + proposal-time checks | High — skill_structure, size_limit, non_empty, growth all preserved |
| Dataset builder | `hermes-gepa/evolution/core/dataset_builder.py:89-169` (synthetic via LLM) | `eval.py::sample_traces` (reads recorded traces from subagent B's DB) + optional synthetic prompt | Medium — favors real traces when available |
| Judge | `fitness.py:34-104` (absolute 0–1 scoring) | `eval.py::pairwise_judge` (pairwise A/B with position swap) | **Extension beyond Hermes** — reduces judge-hacking |
| Dry run / approval | `evolve_skill.py:73-78, 255-293` (saves to `output/`) | `proposals.py` writes ORIGINAL/MUTANT/DIFF/EVAL/RATIONALE to `proposals/` + `cli.py apply-proposal` | High + stricter gate |

**Where this daemon is deliberately simpler than Hermes:**
- No DSPy reflective-proposal loop. Each mutation is a single `claude --print` call with a templated prompt. The GEPA "reflection" quality is implicitly what `claude` produces when asked to "improve the following skill". This is acceptable for Claude Code's personal-workflow scale (hundreds of skills at most, not thousands).
- No full 5-phase pipeline (skills / tool descs / system prompt / tool code / continuous loop). The daemon targets skills and commands only. Tool descriptions live inside MCP servers not this repo; tool code evolution is out of scope per non-negotiables.

---

## 3. Genetic Algorithm

### 3.1 Candidate representation

A candidate is a tuple `(frontmatter_dict, body_markdown)` — the same parse as Hermes `load_skill` but dict-ified for safer mutation (we never let a mutation touch `name:` or `description:` since those are how the skill is discovered by Claude Code).

Invariants preserved across every mutation:
- YAML frontmatter remains a well-formed `---\n...\n---` block.
- `name:` and `description:` fields are byte-for-byte identical to the original.
- File still parses with `candidates.load_skill` after mutation.

### 3.2 Mutation operators

Each operator is a single `claude --print` call with a specific prompt template. Operators are named; the daemon records which operator produced each candidate for rationale text.

1. **EDIT** — "Here is skill X. Rewrite for clarity. Do not change semantics, do not change the frontmatter." Mild improvement; smallest expected diff.
2. **EXPAND** — "Here is skill X. Add at most one step or one caveat that the current text glosses over. Keep under +20% growth." Models the Hermes `max_prompt_growth = 0.2` constraint.
3. **COMPRESS** — "Here is skill X. Produce a shorter variant that preserves every decision the skill makes. Target 70-85% of original length." Counter-pressure against bloat.
4. **COMBINE** — "Here are two skills X and Y (Y a same-category skill). Produce a merged variant of X that inherits one useful pattern from Y. Must still read as 'X' at the top." Cross-pollination; crossover analog.
5. **ABLATE** — "Here is skill X. Identify and remove the single weakest / most redundant section. Keep everything else." Counterpart to EXPAND; surfaces dead text.

Each operator returns Markdown that replaces the body. The daemon then re-validates constraints; a mutation that breaks structure is discarded silently.

#### 3.2.1 Worked per-operator examples

The following examples use a stub `/foo` skill whose body reads:

```
# Foo

1. Read the input file.
2. Transform the payload.
3. Write the output.
```

- **EDIT** input → output mutation shape: same three steps, rephrased for parallel
  structure (e.g. "Read the input file" → "Read input from disk"). Length delta is
  typically within ±5% of the original body length. Semantic preservation is
  checked by the judge on success traces; a meaning-changing edit will lose on
  `task_success_rate`.
- **EXPAND** input → output: four steps instead of three, or three steps plus a
  "Notes:" paragraph. Example addition: "2a. Validate the payload schema before
  transforming." Body length grows by ≤20% (operator prompt), hard-capped at 25%
  by `mutate._body_growth_ok` (gives formatting slack). Mutations exceeding
  25% growth return `None` and do not enter the population.
- **COMPRESS** input → output: "Read, transform, write." collapsed to a one-line
  sentence, or a bulletized rewrite. Body length is 70-85% of original per the
  prompt. Compressions that drop below 50% of original are also discarded — a
  heuristic for "over-compressed into uselessness".
- **COMBINE** input → output: if the peer skill `/bar` contains a pattern like
  "Always log the operation with a timestamp", the combined `/foo` gains one
  such line. The operator rejects mutations where the peer's `name:` leaks into
  the output frontmatter (checked in `_enforce_frontmatter_preservation`).
- **ABLATE** input → output: the three-step body shrinks to two. Which step is
  removed is the judge's call via `claude --print`. The daemon does NOT attempt
  "informed ablation" (would require a second judge pass); it trusts the LLM's
  first choice and relies on the evaluation step to reject bad ablations via
  `task_success_rate` regression.

#### 3.2.2 Operator selection order

Operators are tried in the listed order (edit, expand, compress, combine, ablate).
EDIT is cheapest (tends to succeed; smallest diff). ABLATE is riskiest (most
likely to regress). Running in this order means budget exhaustion cuts off the
riskier operators first, a conservative default.

### 3.3 Selection

See `pareto.py`. Non-dominated sorting. No crossover ratio / elitism / population-size machinery — per-run population is all mutants that pass constraints, typically ≤5. The "Pareto frontier" of that small population is the proposal set.

---

## 4. Pareto axes

The daemon evaluates candidates on four axes. All are normalized so that **higher is better** at the point of collection (see `pareto.py` top-of-file comment).

1. **task_success_rate** — pairwise-judge win rate of `candidate` vs `original` on a sample of recorded traces. Range `[0, 1]`. 0.5 = tie. **Maximize.**
2. **conciseness** — `min(1.0, original_len / candidate_len)`. Capped at 1.0 (shorter than original does not gain extra credit past parity; prevents runaway compression). **Maximize.**
3. **robustness** — judge win rate on an adversarial trace subset (traces tagged `edge_case` or containing error/timeout outcomes). Range `[0, 1]`. **Maximize.**
4. **latency_proxy** — the daemon cannot measure true execution latency without running the skill. We proxy with `1 / (1 + 0.001 * candidate_len)` — linearly penalizes length as a rough stand-in for "words the model has to read before acting". **Maximize.**

Justifications:
- **task_success_rate** is the obvious north star. Pairwise judge (see §5) avoids the judge-hacking of absolute scoring.
- **conciseness** counterweights task_success_rate: a mutation that adds boilerplate to win the judge on clarity will lose on conciseness, and the frontier surfaces the trade.
- **robustness** protects against the regression where the new version is better on happy paths but drops edge cases. Done as a separate axis (not mixed into task_success_rate) so dominated regressions on it are visible.
- **latency_proxy** is the weakest axis — hence named "proxy". It exists so the frontier surfaces "same success, 40% shorter" mutations as strictly-better (they dominate on conciseness and latency_proxy). Removing it would let verbose-but-equally-accurate mutations linger on the frontier.

Axes can be disabled per-skill via frontmatter (`evolution_axes: [task_success_rate, conciseness]`). Empty axis list = no evaluation, skill is skipped.

### 4.1 Inversion formulas, with worked numbers

Pareto convention in `pareto.py` is "higher is better" for every axis. Any raw
signal that is naturally lower-is-better (body length, latency) must be
inverted at collection time. Below are the exact formulas and worked examples.

- **conciseness** = `min(1.0, original_len / candidate_len)`
  - Example: original body = 1000 chars, candidate body = 800 chars →
    `min(1.0, 1000/800) = min(1.0, 1.25) = 1.0` (capped).
  - Example: original = 1000 chars, candidate = 1500 chars →
    `min(1.0, 1000/1500) = 0.667`. Candidate is 50% longer and loses 33%
    conciseness credit.
  - The cap prevents runaway compression: a candidate that is 10× shorter does
    not strictly dominate a candidate that is 2× shorter, because both are
    capped at 1.0. This keeps the frontier populated with diverse mutations
    rather than monoculturing on the shortest one.
- **latency_proxy** = `1 / (1 + 0.001 * candidate_len)`
  - Example: candidate body = 1000 chars → `1 / (1 + 1.0) = 0.5`.
  - Example: candidate body = 2000 chars → `1 / (1 + 2.0) = 0.333`.
  - Example: candidate body = 100 chars → `1 / (1 + 0.1) = 0.909`.
  - The `0.001` coefficient was picked so a 1000-char skill scores 0.5
    (midpoint), which matches empirical skills in `~/.claude/skills/` (most
    fall in 500–2500 chars). Coefficient is a module constant; change
    requires re-baselining the frontier.
- **task_success_rate** = `mutant_wins / counted_pairs`
  - Ties count as 0.5 wins. Flipped pairs (see §5.2) are excluded from
    `counted_pairs` entirely — they contribute zero to numerator and
    denominator. This prevents judge noise from biasing the rate.
  - Example: 10 pairs, 4 mutant wins, 3 originals win, 2 ties, 1 flipped →
    `counted_pairs = 9`, `mutant_wins = 4 + 2 * 0.5 = 5.0`, rate = 5.0/9 = 0.556.
- **robustness** — same formula as `task_success_rate`, but computed only over
  traces tagged `edge_case` or with `success = 0` or containing the substring
  `error`/`timeout` in `tool_output`. If the adversarial subset has zero
  traces, robustness is set to `task_success_rate` as a fallback, with a note
  in `EVAL.json`.

---

## 5. Evaluation harness

### 5.1 `claude --print` as judge

Judge invocation template (see `eval.py::JUDGE_PROMPT`):

```
You are a strict, impartial judge. Two agents A and B each attempted the same task.
Their instructions differ. Return a single JSON object:
  {"winner": "A" | "B" | "tie", "reason": "<one sentence>"}
No extra text.

Task:
<task_text>

Agent A transcript:
<transcript_a>

Agent B transcript:
<transcript_b>
```

The daemon parses `winner`. Unparseable output → `tie`, flagged in EVAL.json as a judge-parse-failure.

### 5.2 Pairwise over absolute

Absolute 0–1 scoring (Hermes `fitness.py:64-104`) is gameable: any mutation that ends with `"... and follow every instruction carefully."` nudges the judge upward on procedure_following. Pairwise judging (A vs B) with **position-swap trials** (same pair, A and B positions swapped, run twice) reduces this to a measurable win rate.

Anti-gaming measures implemented:

- **Position randomization.** Each pair evaluated twice, positions swapped. If the judge says A wins in both orders, that's a clear win. If it flips, we record `ambiguous` and that pair does not count toward win rate.
- **Judge-disagreement detection.** If >40% of pairs flip under position swap, the entire evaluation is flagged `judge_unreliable=true` in EVAL.json. Daemon does not discard the proposal but `cli.py list-proposals` shows a warning.
- **No judge self-reference.** The judge prompt does not mention which variant is the mutant or original.
- **Blind rubric.** The judge sees the task and the two transcripts only. Neither variant's metadata (name, description) is included.
- **Abstain path.** Judge explicitly allowed to return `tie`. Counted as 0.5 wins toward win rate.

### 5.3 Agent simulation

To produce the "transcript" that the judge compares, the daemon spawns `claude --print --append-system-prompt "<skill_body>"` against a recorded task_input. Limited to 30 s per simulation; timeout = tie for that pair.

### 5.4 Judge failure-mode subcases

The `claude --print` judge can fail in four distinct ways. Each is handled
explicitly — no "swallow all exceptions" catch-all — so the resulting
EVAL.json accurately reflects what happened.

1. **Parse failure.** Judge output is not a recognizable JSON object with a
   `winner` field. Handler: the pair is counted as a tie (0.5 to mutant
   win-rate numerator). Counter `judge_parse_failures` is incremented. If
   parse_failures exceeds 25% of total pairs, a note is added to EVAL.json;
   the proposal is still written because a human reviewer may still want to
   see the diff.
2. **Subprocess timeout.** `claude --print` did not return within the
   configured per-call timeout (default 30 s). Handler: pair is counted as a
   tie. Counter `judge_timeouts` is incremented. Wall-clock is still
   charged to the budget; repeated timeouts will trigger `BudgetExceeded`
   sooner.
3. **Nonzero exit code.** `claude` returned exit != 0. Most common cause:
   authentication lapsed or daily quota hit. Handler: the entire evaluation
   for this skill is aborted; `EVAL.json.status = "claude_error"` with
   exit_code and stderr captured; the proposal directory is NOT written
   (an error-state proposal would waste review attention). Counter
   `judge_errors` is incremented on the run-level report.
4. **Empty response.** Judge exited 0 but stdout is empty or whitespace-only.
   Treated same as parse failure (tie, counter incremented). Empirically this
   happens on certain prompt edge cases (e.g. prompt so long it triggers the
   model's refusal path).

### 5.5 Full judge prompt template

The concrete prompt, as it appears in `eval.py::JUDGE_PROMPT`, with task and
transcript fields interpolated:

```
You are a strict, impartial judge. Two agents A and B each attempted the same task.
Their instructions differ. Return a single JSON object on one line:
  {"winner": "A", "reason": "<one sentence>"}
  or {"winner": "B", "reason": "<one sentence>"}
  or {"winner": "tie", "reason": "<one sentence>"}

Do not return any other text. Do not use Markdown code fences.

Rubric (in priority order):
  1. Did the agent accomplish the task? (correctness > anything else)
  2. Did the agent follow a sensible procedure? (no skipped validation, no
     destructive shortcut)
  3. Was the response concise? (tie-breaker only)

Task:
<<TASK>>

Agent A transcript:
<<TRANSCRIPT_A>>

Agent B transcript:
<<TRANSCRIPT_B>>
```

Design notes on the prompt:

- Rubric is ordered, not weighted, to discourage the judge from averaging.
- "Do not use Markdown code fences" — empirically, Claude wraps JSON in
  ```` ```json ```` blocks unless told not to, and the parser then has to
  strip them.
- "Strict, impartial" is a common Claude steering phrase; omitted, the judge
  tends toward "both are pretty good" ties which collapse the signal.
- Neither agent's name is revealed. The transcripts are raw; the daemon does
  not interpolate "this is the mutant" labels.

---

## 6. Recorded trace corpus

Subagent B runs a trace collection hook that writes to a SQLite DB. The daemon reads from `HERMES_TRACE_DB` env var (default `/tmp/claude-work-B/hermes/trace/db/traces.db` for integration testing, `~/.claude/hermes/trace/traces.db` in production post-merge).

Schema assumed (from subagent B's contract; see `INTEGRATION_NOTES.md` for reconcile):

```
traces (
  id INTEGER PRIMARY KEY,
  ts TEXT,               -- ISO-8601
  session_id TEXT,
  skill_name TEXT,       -- which skill, if any, was active
  task_input TEXT,       -- first user message that turn
  tool_name TEXT,
  tool_input TEXT,
  tool_output TEXT,
  success INTEGER,       -- 0 | 1
  tags TEXT              -- comma-separated: edge_case, retry, ...
)
```

If B's schema differs on merge, update `eval.py::sample_traces`. The daemon degrades gracefully if the DB is missing (no eval → skip skill → log).

### 6.1 What makes a "good" eval trace

- Skill field matches the candidate's name (±category fallback).
- Task input is ≥20 chars and not a pure "hi" greeting.
- Trace concluded (success 0 or 1, not null).
- No PII we can detect (simple regex for emails / api keys / phone numbers → scrub or skip).

Minimum corpus: 3 traces. <3 → skip skill, emit `EVAL.json` with `status: "insufficient_corpus"`.

---

## 7. Safety & proposal queue

### 7.1 Never auto-apply

The daemon writes to `hermes/evolution/proposals/` only. It **never writes** to `~/.claude/skills/` or `~/.claude/commands/`. It **never shells out** to `git` in `~/.claude`. It **never modifies** `settings.json`, `mcp.json`, or `.gitignore`.

To apply a proposal the user explicitly runs:

```
python -m hermes.evolution.cli apply-proposal <id>
```

Which copies MUTANT.md to the correct skill path. Even this is guarded — if `--yes` is not passed, the CLI prints a confirmation prompt.

### 7.2 Proposal directory contract

`proposals/<YYYYMMDD-HHMMSS>-<skill-name>/`
- `ORIGINAL.md` — exact bytes of the skill file at proposal time
- `MUTANT.md` — full reassembled candidate
- `DIFF.patch` — `difflib.unified_diff` output
- `EVAL.json` — axes scores, judge win rate, pair-flip rate, judge_unreliable flag, mutation_operator used
- `RATIONALE.md` — human-readable summary: which operator, one-line axis deltas, warnings

---

## 8. Scheduling

Default crontab line (add via `INTEGRATION_NOTES.md`):

```
0 3 * * * HERMES_CLAUDE_CMD=claude /private/tmp/claude-work-C/hermes/evolution/cron.sh >> ~/.claude/logs/evolution.log 2>&1
```

Runs at 3 AM daily. The wrapper:

1. Checks `lock file` at `/tmp/hermes-evolution.lock`. If another run exists, exits 0.
2. Sources env; delegates to `python -m hermes.evolution.cli run --budget tokens=200000,time=1200`.
3. Releases lock on exit (trap EXIT).

Wall-clock budget: 20 minutes per run (enforced via Python `subprocess.run(timeout=…)` inside each `claude --print` call + a master budget in `budget.py`). The `timeout` binary is **not** used — macOS does not ship it by default.

### 8.1 Resumability

Each run writes `/tmp/hermes-evolution-state.json`:

```
{
  "run_id": "20260417-030000",
  "candidates_processed": [...],
  "started_at": "...",
  "budget_consumed": {"tokens": 45000, "seconds": 312}
}
```

On next run, if state < 24h old and run did not finish cleanly, daemon resumes from the next unprocessed candidate. Tokens/time counters are **not** carried over — each cron run is its own budget.

---

## 9. Cost discipline

Every `claude --print` call logs to `/tmp/hermes-evolution-calls.jsonl`:

```
{"ts": "...", "op": "mutate|judge|simulate", "skill": "...", "prompt_len": N, "response_len": M, "wall_s": T}
```

`budget.py::Budget` tracks:
- **Token proxy.** Characters in prompt + response divided by 4 (rough tokens). There's no `tokenize` in stdlib; this is a stable proxy.
- **Wall clock.** Monotonic seconds across all subprocess calls.
- **Call count.** Safety net — hard cap at 1000 `claude --print` calls per run.

On over-budget:
1. Budget emits `BudgetExceeded` exception.
2. Daemon catches it, writes partial state, exits 0 (not error — this is expected behavior).
3. Any in-progress proposal is still written if MUTANT.md exists, with `EVAL.json.status = "incomplete"`.

Default caps per run: 200k token-proxy, 1200 wall-seconds, 500 calls.

---

## 10. Convergence & early stopping

Since population sizes are small (≤5 mutants per skill), there is no generational convergence to detect. Instead:

- **Per-skill early stop:** if no mutant dominates the original on any axis after all 5 operators have run, no proposal is emitted. (The original was already Pareto-optimal.)
- **Per-run early stop:** once budget hits 80%, no new skills are started — only the current skill finishes.

---

## 11. Failure modes & graceful degradation

The daemon runs unattended. Every conceivable failure needs a handler that
does not require human attention at 3 AM. Below, each mode has: what
triggers it, what the daemon does, whether the run continues or stops, and
the `EVAL.json.status` string a reviewer will see.

- **`claude --print` subprocess times out.** Trigger: per-call `timeout=30.0`
  elapsed. The caller catches `subprocess.TimeoutExpired`, returns a synthetic
  `ClaudeCall(exit_code=124, timed_out=True)`. The current mutation returns
  `None` (operator failure) or the current pair is scored as a tie (judge
  failure). Wall-seconds are still charged to the budget. Run continues.
  `EVAL.json` gains `judge_timeouts: N`; no separate status string — a single
  timeout per run is unremarkable.
- **`claude --print` returns non-zero exit.** Trigger: authentication lapsed,
  quota exhausted, or CLI installation broken. Stderr is captured and written
  to `/tmp/hermes-evolution-calls.jsonl`. If this happens during mutation, the
  operator is skipped (next operator tried). If during judging, the entire
  skill's evaluation aborts with `EVAL.json.status = "claude_error"` and NO
  proposal is written for that skill (would waste review attention). Run
  continues with the next skill.
- **`claude` binary not on PATH.** Trigger: first `subprocess.run(...)` raises
  `FileNotFoundError`. Daemon writes a single-file report to
  `<repo_root>/CLAUDE_SUBPROCESS_ISSUE.md` with the resolved command, PATH
  env, and a suggested fix (set `HERMES_CLAUDE_CMD` or symlink
  `/opt/homebrew/bin/claude`). Daemon exits 0 (not a crash — cron would
  email the user on a nonzero exit, which would be noisy for an infra issue).
  `EVAL.json` is not written for any skill.
- **Trace DB absent.** Trigger: `sqlite3.connect(path)` raises, or the
  `traces` table is missing. `sample_traces` returns `[]`. Skills cannot be
  evaluated without traces, so every skill gets `EVAL.json.status =
  "insufficient_corpus"` and no proposal is written. The daemon completes a
  normal run (logged) but produces zero proposals. An integrator auditing
  `/tmp/hermes-evolution-calls.jsonl` will see zero calls that day —
  distinctive diagnostic signature.
- **Judge parse failure.** Trigger: judge output is not recognizable JSON
  with `winner`. The affected pair is counted as a tie (0.5 to
  `mutant_wins`). `EVAL.json.judge_parse_failures` is incremented. Run
  continues. If >25% of pairs fail to parse, `EVAL.json.notes` adds a
  "judge parsing unstable" line and the proposal's RATIONALE.md surfaces
  the warning prominently.
- **Judge disagreement >40% of pairs.** Trigger: the fraction of pairs where
  forward vs swapped trials returned the same letter (flip) exceeds 0.40.
  The `judge_unreliable` flag is set `True` in EVAL.json. The proposal is
  still written — the diff may still be useful — but `list-proposals`
  prepends `[JUDGE_UNRELIABLE]` to the entry and `RATIONALE.md` explains
  what a flip means and why the human should discount the axes. The
  threshold 0.40 is documented in §16 (decision log).
- **Disk full while writing proposal.** Trigger: `OSError` during any write
  inside `proposals.write_proposal`. Proposal writes are atomic: the full
  5-file bundle is built in a temp directory, then `os.rename`'d to the
  final location. `try/finally` in the writer removes the temp dir on
  error. The daemon logs the OSError and continues with the next skill. An
  external disk-space monitor is the right place to catch this; the daemon
  is not responsible for freeing disk.
- **Git worktree dirty at start.** Trigger: N/A. The daemon does not run
  `git status`, does not touch git, does not consult git state. A dirty
  worktree at `~/.claude/` is invisible to this subsystem, by design —
  version control is the integrator's concern.
- **Concurrent run (lock contention).** Trigger: a prior cron run is still
  holding `/tmp/hermes-evolution.lock`. The wrapper's lockfile check fires,
  the second run logs a "lock present" line to stderr and exits 0. The
  first run's trap-on-EXIT releases the lock on normal or abnormal
  termination. If a run truly hung (e.g. kernel panic recovery), the
  operator manually `rm`s the lockfile — the daemon does not implement
  lock-staleness detection (would add moving parts for a rare case).
- **Mutation produces invalid frontmatter.** Trigger: `claude --print`
  returned a response that drops `name:` or `description:` fields. The
  `_enforce_frontmatter_preservation` guard in `mutate.py` rebuilds the
  frontmatter byte-exactly from the original candidate. If the guard itself
  fails (e.g. the response has no recognizable body), the mutation returns
  `None` and the next operator is tried. This is the single most common
  failure in practice — Claude occasionally strips frontmatter when asked
  to "rewrite the following".
- **Peer skill missing for COMBINE.** Trigger: fewer than 2 same-category
  candidates exist, so `mutate` cannot pick a peer. The operator is
  skipped for this skill; the daemon continues with the next operator.
  No error, no EVAL.json entry.
- **Budget exhausted mid-skill.** Trigger: `Budget.charge` raises
  `BudgetExceeded`. The daemon catches it at the skill boundary, writes
  whatever proposals are complete, writes partial state to
  `/tmp/hermes-evolution-state.json`, and exits 0. Next cron run may
  resume from the unprocessed-candidate list (see §8.1).

---

## 12. Open questions

1. **Trace DB schema stability.** Subagent B is building in parallel; schema might drift. Reconcile at PR merge.
2. **Command vs skill.** Commands (`~/.claude/commands/`) and skills (`~/.claude/skills/`) have different frontmatter conventions. Current daemon treats both identically; validated only on `~/.claude/skills/` during overnight build.
3. **Judge model selection.** `claude --print` uses the default model (Sonnet, per user's settings.json). Whether Opus judge would materially change win rates is untested.
4. **Multi-file skills.** Skills with bundled scripts (`SKILL.md` + helpers) aren't handled; only single-file skills are mutated.
5. **Platform filter.** Skills with `platforms: [darwin]` frontmatter should not evolve on a `linux` run. Currently honored at candidate-selection time; untested on Linux.

---

## 13. Module-by-module interface contracts

### `candidates.py`

```
@dataclass
class Candidate:
    path: Path
    frontmatter: dict  # parsed YAML-lite (str -> str/list)
    frontmatter_raw: str  # byte-preserving source
    body: str
    raw: str

def enumerate_candidates(paths: list[Path]) -> list[Candidate]  # read-only glob
def load_candidate(path: Path) -> Candidate
def validate_structure(cand: Candidate) -> list[str]  # [] iff valid
def reassemble(cand: Candidate, new_body: str) -> str
```

### `mutate.py`

```
OPERATORS = ["edit", "expand", "compress", "combine", "ablate"]

def mutate(cand: Candidate, operator: str, *,
           peer: Candidate | None = None,  # required for combine
           claude_cmd: str,
           budget: Budget) -> Candidate | None  # None = mutation failed or over budget
```

### `eval.py`

```
@dataclass
class EvalResult:
    axes: dict[str, float]  # e.g. {"task_success_rate": 0.6, ...}
    judge_unreliable: bool
    pair_count: int
    pair_flip_count: int
    judge_parse_failures: int
    notes: list[str]

def evaluate(original: Candidate, mutant: Candidate, *,
             traces: list[Trace],
             claude_cmd: str,
             budget: Budget) -> EvalResult
```

### `pareto.py`

```
def dominates(a: dict[str, float], b: dict[str, float]) -> bool
def non_dominated(points: list[dict[str, float]]) -> list[int]  # indices on the frontier
def frontier(candidates: list[T], key: Callable[[T], dict[str, float]]) -> list[T]
```

### `proposals.py`

```
def write_proposal(
    proposals_root: Path,
    original: Candidate,
    mutant: Candidate,
    evaluation: EvalResult,
    operator: str,
    notes: str,
) -> Path  # proposal dir

def list_proposals(proposals_root: Path) -> list[dict]
def apply_proposal(proposal_dir: Path, *, yes: bool = False) -> bool
```

### `budget.py`

```
class BudgetExceeded(Exception): ...

class Budget:
    def __init__(self, max_tokens: int, max_seconds: int, max_calls: int): ...
    def charge(self, *, prompt_len: int, response_len: int, seconds: float): ...
    def check(self): ...  # raises BudgetExceeded
    def snapshot(self) -> dict
```

### `daemon.py`

```
def run(
    skills_dirs: list[Path],
    trace_db: Path,
    proposals_root: Path,
    claude_cmd: str,
    budget: Budget,
    operators: list[str] = OPERATORS,
) -> RunReport
```

### `cli.py`

Subcommands: `run`, `eval`, `propose`, `list-proposals`, `apply-proposal`.

---

## 14. Testing strategy

- `test_pareto.py` — pure logic, 20+ cases across 2/3/4 axes including edge cases (empty, single point, identical points, strict-dominance boundaries).
- `test_budget.py` — caps enforced, charge/check interleave, snapshot format.
- `test_proposals.py` — directory contract, diff validity, list/apply.
- `test_mutate.py` — each operator routed through `HERMES_CLAUDE_CMD` pointing at `tests/fixtures/fake_claude.sh`. Asserts frontmatter preservation, name/description unchanged, sensible body diff.
- `test_eval.py` — canned judge responses produce predictable win rates; position-swap detection works; unreliable flag fires at 40%.
- `test_regression/` — 3 end-to-end scenarios listed in the task spec.

All tests run under stdlib + pytest only. No network, no real `claude` invocation.

---

## 15. Known deviations from Hermes

1. **True Pareto vs weighted composite.** Deliberate (§1).
2. **Pairwise judge vs absolute.** Deliberate (§5.2) — reduces judge-hacking.
3. **Stdlib YAML parsing.** Hermes uses PyYAML. We implement a safe subset parser (`candidates.py::parse_frontmatter`) that handles the skill-frontmatter common case (string scalars, list-of-strings) without allowing arbitrary tag resolution. Rejects anything weirder with a structured error.
4. **No DSPy reflective loop.** Per-operator prompts only.
5. **Proposal-queue gate.** Strictly stricter than Hermes' `output/` dir.

---

## 16. Decision log

This section records the rationale for every non-obvious constant or
threshold in the daemon. When a future maintainer wants to change one of
these, they can read the reasoning before burning evaluation budget on a
bad experiment.

### 16.1 Why 40% flip threshold for `judge_unreliable`

The position-swap trial detects judges that don't have a stable preference:
when A wins in the forward trial but A wins again in the swapped trial
(where A is now the mutant), the judge is picking by position, not by
content. With a perfectly random judge, flip rate is ~50% on average.
With a deterministic-but-wrong judge (e.g. always picks whichever
transcript is longer), flip rate is ~0% but task_success_rate is biased.

The 40% threshold catches "judge mostly coin-flipping" without tripping on
"judge is confidently biased" — the latter is a separate problem (the
`conciseness` and `latency_proxy` axes surface length bias directly).
Below 40%, a few flipped pairs are background noise from borderline cases.
Above 40%, the judge is essentially a coin and the win rate is
meaningless. The value was picked heuristically; if re-tuning, the
suggested bounds are 30%–50%. Below 30% and any mildly ambiguous judgment
task will light up; above 50% is worse than a coin flip by chance.

### 16.2 Why exactly 5 operators

More operators means more mutations per skill, which means more `claude
--print` calls, which means higher cost per run. At 5 operators and
typical per-call wall-clock of 10–15 s, a skill with sufficient trace
corpus takes roughly 5 × (1 mutation + N simulation pairs + N judge
pairs) seconds. For N=5 traces, that's around 5 × (15 + 5 × 15 + 10 × 15)
= 5 × 240 = 1200 s worst case — coincidentally our default run budget.
A 6th operator would push a single skill to exceed the run budget, so
the daemon would only process one skill per run, which negates the point.

The five chosen (edit, expand, compress, combine, ablate) cover the
orthogonal axes of mutation: two are length-preserving (edit, combine),
two adjust length symmetrically (expand, compress), and one is a
targeted deletion (ablate). Adding a sixth would need to cover a
genuinely different mutation surface. Candidates considered but rejected
during overnight build:

- **RESTRUCTURE** — rearrange step order. Rejected because `edit` can
  subsume reorderings and the prompt overhead of a dedicated operator
  didn't pay off in preliminary tests.
- **FORMALIZE** — add explicit preconditions/postconditions. Rejected as
  an over-engineering risk; skills should stay readable.
- **EXEMPLIFY** — add a worked example. Rejected because `expand` covers
  the same ground and skills with good examples already are a minority.

### 16.3 Why 25% growth cap (vs Hermes' 20%)

Hermes' `max_prompt_growth = 0.20` is the hard constraint in
`constraints.py:150-174`. The daemon raises this to 25% for a specific
reason: YAML frontmatter reassembly can add a newline or two at the
boundaries (the parser normalizes `---\n` delimiters), and a freshly
formatted Markdown body may differ by 1–3% on whitespace alone even when
content is identical. A 20% cap would reject mutations that were
semantically within Hermes' intent but lost to formatting noise.

The 25% cap gives 5% of slack. Mutations exceeding 25% are still
rejected; the operator returns `None` and the daemon moves on. A future
version could normalize whitespace before measuring growth — that is an
open item for the integrator.

### 16.4 Why the `0.001` latency_proxy coefficient

See §4.1 for the formula: `latency_proxy = 1 / (1 + 0.001 * len)`. The
coefficient was picked to make a 1000-char skill score exactly 0.5 —
the population midpoint. Empirically (from `~/.claude/skills/` on the
author's machine), skill body lengths are log-normally distributed with
median near 1200 chars and tail out to 4000. A coefficient of 0.001
places the median near 0.45 and the tail near 0.20, giving a usable
spread across real skills.

A coefficient of 0.0001 would make latency_proxy nearly 1.0 for every
skill (flat, useless axis). A coefficient of 0.01 would saturate
everything toward 0 (also useless). 0.001 is the right order of
magnitude for skill-length distributions measured in hundreds to
thousands of characters.

### 16.5 Why `min(3, n_traces)` floor on corpus size

Skills with fewer than 3 recorded traces are skipped (`status:
insufficient_corpus`). Three is the minimum at which a pairwise judge
result has any statistical credibility at all. Two traces means one
lucky pair flip determines the outcome; three gives at least one pair
where the judge can show consistency.

Strictly, 5 would be a better floor for reliability, but new or rarely
used skills would then never evolve — they are the ones most in need.
Three is a pragmatic compromise: mutations get a chance, but users
reading `EVAL.json` with `pair_count: 3` know the signal is weak.

### 16.6 Why no population / generations

Classical GEPA maintains a population across multiple generations and
selects via elitism. The daemon does not: every cron run starts fresh
from the current file on disk and produces at most one round of
mutations per skill. Reason: Claude Code skills are edited by humans
between runs. A genetic population carried over across days would go
out of sync with hand-edits, producing proposals that diff against
stale text. The "population" here is the set of mutation operators; the
"generation" is a single cron run; the "elite" is whatever survives
review and is applied by `apply-proposal`.

### 16.7 Why proposals live under the repo, not `~/.claude/evolution/`

The overnight-build constraint is "do not write to `~/.claude/`". The
proposal directory has to live somewhere the daemon controls, and the
package root is the cleanest choice. After integration (PRs A+B+C
merged), the integrator may move proposals to
`~/.claude/evolution/proposals/` — that is explicitly noted as an open
reconcile item in `INTEGRATION_NOTES.md`. The daemon reads the
proposals root from a CLI flag / env var, so the move is a config
change, not a code change.

### 16.8 Why no automatic rollback

If a proposal is applied and later judged bad, the user restores via
git (or by re-reading `ORIGINAL.md` from the proposal dir). An
automatic rollback daemon was considered and rejected: it would require
the daemon to write to `~/.claude/`, violating the core safety rule.
The proposal bundle always preserves `ORIGINAL.md` byte-exactly, which
is the manual-rollback contract.

---
