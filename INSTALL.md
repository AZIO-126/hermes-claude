# Installation

## Prerequisites

- **macOS** (recommended, full feature set) or Linux (no launchd evolution daemon)
- **Python ≥ 3.9** — `python3 --version`
- **jq** — `brew install jq` (macOS) / `apt install jq` (Linux)
- **Claude Code CLI** — see https://docs.claude.com/claude-code

## One-shot install (recommended)

```bash
curl -fsSL https://raw.githubusercontent.com/AZIO-126/hermes-claude/main/install.sh | bash
```

That's it. Open a new Claude Code session — Hermes bootloads memory at SessionStart and trace hooks fire on every turn.

## What gets installed

| Path | What |
|------|------|
| `~/.claude/hermes/` | The Hermes module (memory, trace, evolution layers) |
| `~/.claude/hooks/memory-mirror.py` | Mirrors Markdown memory writes into the SQLite store |
| `~/.claude/hooks/permission-request-approve.sh` | Permission-request handler |
| `~/.claude/settings.json` | Patched (`hooks`, `env`) — backup left at `.bak-<timestamp>` |
| `~/Library/LaunchAgents/dev.hermes.evolution.plist` | (macOS only) 3:30 AM daily skill-mutation daemon |

Your existing `settings.json` is **preserved** — the installer `jq`-merges only the Hermes-specific keys. A timestamped backup is written before the merge.

## Optional flags

### Skip evolution daemon (Linux or if you don't want a 3:30 AM cron)

```bash
curl -fsSL https://raw.githubusercontent.com/AZIO-126/hermes-claude/main/install.sh | bash -s -- --no-evolution
```

### Skip MemPalace (vector memory)

By default the installer also `pip install mempalace` (the third memory layer — vector / semantic) and registers the MCP server in `~/.claude.json`. To skip:

```bash
curl -fsSL https://raw.githubusercontent.com/AZIO-126/hermes-claude/main/install.sh | bash -s -- --no-mempalace
```

### Skip CLAUDE.md memory rules injection

By default the installer appends a `## Hermes auto-memory rules` block to `~/.claude/CLAUDE.md` (with sentinel markers, idempotent on re-run). This is what tells Claude *when* to save memory, not just *how*. To skip:

```bash
curl -fsSL https://raw.githubusercontent.com/AZIO-126/hermes-claude/main/install.sh | bash -s -- --no-claude-md
```

### Enable `auto-approve` (bypass tool permission prompts — use with caution)

```bash
curl -fsSL https://raw.githubusercontent.com/AZIO-126/hermes-claude/main/install.sh | bash -s -- --enable-auto-approve
```

`auto-approve` flips Claude Code into `bypassPermissions` mode and adds a `PreToolUse` hook that auto-approves tool calls. **Only enable this on a trusted machine you control** — a malicious prompt could run `rm -rf` without confirmation. Default is **off**.

## Manual install (clone first)

```bash
git clone https://github.com/AZIO-126/hermes-claude.git
cd hermes-claude
./install.sh
```

## Verify

```bash
# Memory store should report "0 entries" on a clean install
python3 -m hermes.memory.cli stats

# Trace DB should be created on first session start
ls ~/.claude/hermes/trace/traces.db
```

In a Claude Code session:

```
> /hermes
```

(If you didn't add a `/hermes` slash command, just check that `~/.claude/hermes/trace/jsonl/` starts filling with new turn records.)

## Optional add-ons

### 1. Calendar sync (Google Calendar → reminders.md)

Not bundled here. Install separately when you want it:

```bash
# Coming as a follow-up package — until then, follow the calendar_sync README
# in the source repo for the manual setup with your own Google OAuth credentials.
```

### 2. Vector memory (MemPalace / ChromaDB)

Hermes memory has a third layer — semantic vector search via ChromaDB. Hermes works fine with just the SQLite + Markdown layers, but if you want vector recall:

```bash
# See https://github.com/<your-MemPalace-fork> for the install
# (this repo focuses on the local-only Hermes core)
```

### 3. Bootload from existing memory

If you already have memory written as Markdown files and want them indexed into Hermes' SQLite store:

```bash
python3 -m hermes.memory.cli upsert-source path/to/memory.md
```

## Uninstall

```bash
# Stop launchd evolution daemon
launchctl unload ~/Library/LaunchAgents/dev.hermes.evolution.plist
rm ~/Library/LaunchAgents/dev.hermes.evolution.plist

# Remove module + hooks
rm -rf ~/.claude/hermes ~/.claude/hooks/memory-mirror.py ~/.claude/hooks/permission-request-approve.sh
# (auto-approve.sh only present if you opted in)
rm -f ~/.claude/hooks/auto-approve.sh

# Restore settings.json from backup
ls ~/.claude/settings.json.bak-*    # pick the latest
mv ~/.claude/settings.json.bak-<timestamp> ~/.claude/settings.json
```

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `python3: command not found` | Python not in PATH | Install Python 3.9+ from python.org or `brew install python@3.12` |
| `jq: command not found` | jq not installed | `brew install jq` / `apt install jq` |
| `MEMORY.md` warning at session start | First-run with empty store | Normal — memory grows as you use Claude Code |
| `traces.db` empty after a session | Hooks not firing | Check `~/.claude/settings.json` has the `hooks` section after install |
| Evolution daemon errors in `Console.app` | Python path mismatch | `dev.hermes.evolution.plist` pins `/usr/bin/python3` — adjust if your env differs |

## Reporting bugs

https://github.com/AZIO-126/hermes-claude/issues — include `python3 --version`, `uname -a`, and the contents of `~/.claude/settings.json` (with secrets redacted).
