## Summary

Offline GEPA-style evolution daemon for Claude Code skills and commands. Mutates skill files via `claude --print`, evaluates variants with a pairwise `claude --print` judge on recorded traces, applies **true Pareto non-dominated selection** (a deliberate extension beyond Hermes' weighted composite in `hermes-gepa/evolution/core/fitness.py:23-31`), writes proposals to a human-review queue, and **never auto-applies**.

Zero paid API. Every `claude --print` call is redirected to a canned shell script in tests via `HERMES_CLAUDE_CMD`.

## What's in this PR

- `hermes/evolution/SPEC.md` — 15-section design doc with Hermes reference map, axis justification, safety rationale
- `hermes/evolution/pareto.py` — stdlib non-dominated sorting (convention: higher-is-better on every axis; `invert_minimize` helper)
- `hermes/evolution/budget.py` — token/time/call caps with soft-exhausted signal
- `hermes/evolution/candidates.py` — read-only YAML-lite skill parser, structural validation mirroring `hermes-gepa/evolution/core/constraints.py:150-174`
- `hermes/evolution/mutate.py` — five operators (edit/expand/compress/combine/ablate), each a single `claude --print` call with a templated prompt and frontmatter-preservation guard
- `hermes/evolution/eval.py` — pairwise judge with position-swap disagreement detection (extension beyond Hermes' absolute-score `fitness.py:64-104`)
- `hermes/evolution/proposals.py` — 5-file bundle writer (`ORIGINAL`/`MUTANT`/`DIFF`/`EVAL`/`RATIONALE`), `apply_proposal` gated by explicit `yes=True`
- `hermes/evolution/claude_cli.py` — single subprocess choke point honoring `HERMES_CLAUDE_CMD`
- `hermes/evolution/daemon.py` — main loop with resumable state file
- `hermes/evolution/cli.py` — argparse CLI: `run | list-proposals | apply-proposal | eval | propose`
- `hermes/evolution/cron.sh` — macOS-compatible wrapper (no `timeout` binary; lockfile + trap)
- `hermes/evolution/tests/` — 118 tests passing, stdlib + pytest only
- `INTEGRATION_NOTES.md` (repo root) — cron line, schema assumptions, human approval ritual

## Test plan

- [x] `python -m pytest hermes/evolution/tests -v` — 118 passed, 0 failed, ~7s on macOS / Python 3.9
- [x] Pareto engine: 28 tests across 2/3/4 axes, ties, missing axes, empty, single-point
- [x] Budget: 16 tests covering all three caps, soft-exhausted, JSONL logging, failure swallowing
- [x] Mutate: 25 tests with `HERMES_CLAUDE_CMD` mocked — each operator, frontmatter preservation, growth ceiling, timeout, nonzero exit, unparseable response
- [x] Eval: 28 tests — pairwise verdict parsing, position-swap flip detection, PII scrubbing, sqlite trace sampling, budget-exhausted paths
- [x] Proposals: 18 tests — 5-file bundle, diff validity, newest-first listing, `apply_proposal` permission gate
- [x] Regression: 3 end-to-end scenarios per task spec (obvious improvement, budget exhaustion, judge disagreement)

## Deliberate deviations from Hermes

1. **True Pareto vs weighted composite** — `fitness.py:23-31` uses `0.5·correctness + 0.3·procedure + 0.2·conciseness`. We keep axes separate and return the full non-dominated frontier. See SPEC.md §1.
2. **Pairwise judge with swap** — `fitness.py:64-104` uses absolute 0-1 scoring. Pairwise (A vs B) with position swap reduces judge-hacking; disagreement flagged via `judge_unreliable`. See SPEC.md §5.2.
3. **Strict proposal queue** — Hermes' `evolve_skill.py:255-293` writes evolved skills to `output/`. We go further: 5-file bundle with explicit `--yes` gate for apply.
4. **stdlib only** — No DSPy, no PyYAML, no `click`. YAML-lite parser handles the skill-frontmatter subset safely.

## Non-negotiables honored

- Zero paid API: every `claude --print` routed through `HERMES_CLAUDE_CMD`, mocked in tests
- Worktree only: `/private/tmp/claude-work-C`, branch `feat/evolution-daemon`
- Did not touch `settings.json`, `mcp.json`, `.gitignore`
- Did not write to `~/.claude/commands/` or `~/.claude/skills/` — `apply_proposal` is user-invoked CLI only
- Hermes source line numbers cited in module docstrings

## Open items for integrator

- Reconcile trace DB schema against subagent B's final shape (see INTEGRATION_NOTES.md)
- Decide final proposal root path
- Confirm `claude` is on cron PATH (often minimal; may need `/opt/homebrew/bin/claude`)

Generated with [Claude Code](https://claude.com/claude-code)
