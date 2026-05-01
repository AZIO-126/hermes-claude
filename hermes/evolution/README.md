# Hermes Evolution Daemon

Offline GEPA-style evolution of Claude Code skills. Mutates skill files,
scores with pairwise `claude --print` judge on recorded traces, applies
Pareto selection, writes proposals to a queue. Never auto-applies.

## Quick start

```bash
# One pass, using defaults (reads ~/.claude/skills/, ~/.claude/commands/,
# ~/trace/db/traces.db via subagent B; writes to hermes/evolution/proposals/)
python -m hermes.evolution.cli run

# Review proposals
python -m hermes.evolution.cli list-proposals

# Apply one (copies MUTANT.md to the real skill path)
python -m hermes.evolution.cli apply-proposal 20260417-030000-my-skill --yes
```

## Worked example

```bash
# Prepare a stub skill
cat > /tmp/demo/skills/example.md <<'EOF'
---
name: example
description: Does the example thing
---

# Example

1. Do step one.
2. Report.
EOF

# Seed a trace DB (subagent B's schema)
sqlite3 /tmp/demo/traces.db <<'SQL'
CREATE TABLE traces (skill_name TEXT, task_input TEXT, success INTEGER, tags TEXT);
INSERT INTO traces VALUES
 ('example', 'do the example for my onboarding script thanks', 1, ''),
 ('example', 'run example on this odd input and handle errors', 0, 'edge_case'),
 ('example', 'example: produce the summary report for Q2', 1, '');
SQL

# Run one pass
HERMES_CLAUDE_CMD=claude python -m hermes.evolution.cli run \
    --skills-root /tmp/demo/skills \
    --trace-db /tmp/demo/traces.db \
    --proposals-root /tmp/demo/proposals \
    --budget tokens=50000,time=300,calls=100 \
    --timeout 30.0

# Review
python -m hermes.evolution.cli list-proposals --proposals-root /tmp/demo/proposals

# Dry run an apply
python -m hermes.evolution.cli apply-proposal <id> \
    --proposals-root /tmp/demo/proposals --dry-run

# Actually apply (only after you read DIFF.patch)
python -m hermes.evolution.cli apply-proposal <id> \
    --proposals-root /tmp/demo/proposals --yes
```

## Files

- `SPEC.md` — design doc, axis justification, Hermes reference map
- `pareto.py` — non-dominated frontier, stdlib only
- `budget.py` — token/time/call caps; over-budget = BudgetExceeded
- `candidates.py` — read-only skill loading + YAML-lite parse
- `mutate.py` — 5 operators via `claude --print`
- `eval.py` — pairwise judge + trace sampling
- `proposals.py` — 5-file bundle writer
- `daemon.py` — main loop
- `cli.py` — argparse surface
- `cron.sh` — wrapper (macOS-compat, no `timeout` binary)
- `tests/` — 118 tests, pure pytest, no network

## Operator cheatsheet

- `edit` — rewrite for clarity, preserve semantics
- `expand` — add ≤1 missing step (≤+20% growth)
- `compress` — target 70-85% of original length
- `combine` — merge one pattern from a peer skill
- `ablate` — remove the single weakest section

## Safety

Proposals never auto-apply. The ONLY write path to `~/.claude/` is
`cli.py apply-proposal <id> --yes`, guarded by an explicit PermissionError
if `--yes` is missing. See `SPEC.md` §7.
