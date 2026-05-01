<!-- HERMES-CLAUDE-MEMORY-RULES BEGIN — managed by hermes-claude installer; do not edit between markers -->

## Hermes auto-memory rules

You have a persistent memory layer (Hermes — `~/.claude/hermes/memory.db`) plus a Markdown backup at the project's `_claude-memory/` directory. The SessionStart bootload hook auto-injects relevant memory into each new session. Your job is to **keep that store accurate and current**.

### When to save a memory

Save proactively, even without an explicit "remember this" request:

- **User identity / preferences / role** — e.g. "I'm a data scientist", "I prefer terse responses", "my name is X". Save as a `user` memory.
- **Feedback / corrections / validated approaches** — when the user says "don't do X" or "yes, exactly that" to a non-obvious choice. Save as `feedback`. Include *why* — the reason behind the rule.
- **Project state** — who's doing what / why / by when, especially if it has a deadline or motivates a scope decision. Save as `project`. Convert relative dates ("Thursday") to absolute ("2026-05-08").
- **External resource pointers** — "bugs are in Linear project FOO", "use the Grafana dashboard at X". Save as `reference`.

Skip:
- Code patterns, conventions, file paths — derivable from reading the project.
- Git history / commit info — `git log` is authoritative.
- Debug fix recipes for already-fixed bugs — the fix is in the code.

### How to save

Write the memory as a Markdown file under `_claude-memory/<type>_<topic>.md` with frontmatter:

```markdown
---
name: <short title>
description: <one-line — used for relevance ranking>
type: user | feedback | project | reference
---

<body — for feedback/project, structure as: rule, then **Why:**, then **How to apply:**>
```

Then add a one-line index entry to `_claude-memory/MEMORY.md`:

```
- [Title](file.md) — one-line hook
```

The PostToolUse hook will mirror your write into the SQLite store automatically. **You don't need to invoke any extra command — just write the .md file.**

### When to access memory

- When user references prior conversations.
- When you'd benefit from knowing the user's preferences before answering.
- Before recommending something the memory says exists — verify it still does (file paths can rot, flags can be removed).

### Hermes nudges

The `Stop` hook injects nudges when patterns trip thresholds:

- `skill_review` (every ~10 turns) — review recent work; save or update a skill if a workflow repeated.
- `tool_sequence` (≥5 distinct tools chained) — codify the chain into a reusable skill.
- `error_retry` (≥3 consecutive errors) — save an `error_resolution` memory or harden the relevant skill.

Treat nudges as **action triggers**, not soft reminders. If you see the same nudge 3+ times in a session without acting, you're rationalizing — stop and respond, or document why no action is warranted.

<!-- HERMES-CLAUDE-MEMORY-RULES END -->
