#!/bin/bash
# hermes-claude installer.
#
# Installs the Hermes self-evolving agent scaffolding into ~/.claude/.
# Idempotent — re-running upgrades in place without losing user state.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/AZIO-126/hermes-claude/main/install.sh | bash
#   ./install.sh                              # in-tree run from a clone
#   ./install.sh --no-evolution               # skip launchd evolution daemon
#   ./install.sh --enable-auto-approve        # opt in to bypassPermissions hook
#   ./install.sh --no-mempalace               # skip pip install mempalace + MCP registration
#   ./install.sh --no-claude-md               # skip injecting memory rules into ~/.claude/CLAUDE.md
#
# Prereqs:
#   - macOS or Linux
#   - Python >= 3.9
#   - jq (brew install jq / apt install jq)
#   - Claude Code CLI

set -euo pipefail

BUNDLE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLAUDE="${HOME}/.claude"
LA="${HOME}/Library/LaunchAgents"
STAMP="$(date +%Y%m%d-%H%M%S)"

ENABLE_EVOLUTION=1
ENABLE_AUTO_APPROVE=0
ENABLE_MEMPALACE=1
WRITE_CLAUDE_MD=1

while [ "$#" -gt 0 ]; do
  case "$1" in
    --no-evolution)        ENABLE_EVOLUTION=0 ;;
    --enable-auto-approve) ENABLE_AUTO_APPROVE=1 ;;
    --no-mempalace)        ENABLE_MEMPALACE=0 ;;
    --no-claude-md)        WRITE_CLAUDE_MD=0 ;;
    -h|--help)             sed -n '2,22p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
  shift
done

say()  { printf '\033[1;36m[hermes-claude]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[hermes-claude]\033[0m %s\n' "$*" >&2; }
err()  { printf '\033[1;31m[hermes-claude]\033[0m %s\n' "$*" >&2; }

# ---------- Prereq check ----------
say "checking prerequisites…"
command -v jq      >/dev/null 2>&1 || { err "missing: jq (brew install jq)"; exit 1; }
command -v python3 >/dev/null 2>&1 || { err "missing: python3 (>= 3.9 required)"; exit 1; }
PY_VER=$(python3 -c 'import sys;print(".".join(map(str,sys.version_info[:2])))')
say "python3: $PY_VER"
case "$PY_VER" in
  3.9|3.1[0-9]) ;;
  *) warn "python3 $PY_VER untested — Hermes targets 3.9+; mileage may vary." ;;
esac

# ---------- If install.sh was piped from curl, clone the repo first ----------
if [ ! -d "$BUNDLE/hermes" ]; then
  TMPDIR_CLONE=$(mktemp -d -t hermes-claude.XXXX)
  say "running from curl pipe — cloning repo to $TMPDIR_CLONE"
  command -v git >/dev/null 2>&1 || { err "missing: git"; exit 1; }
  git clone --depth 1 https://github.com/AZIO-126/hermes-claude.git "$TMPDIR_CLONE" >/dev/null
  BUNDLE="$TMPDIR_CLONE"
fi

mkdir -p "$CLAUDE/hooks" "$LA"

# ---------- Hermes module ----------
say "installing hermes/ module → $CLAUDE/hermes/"
rsync -a \
  --exclude '__pycache__/' --exclude '*.pyc' \
  --exclude 'memory.db'    --exclude 'memory.db-*' --exclude 'memory.db.lock' \
  --exclude 'trace/jsonl/' --exclude 'trace/nudges/' --exclude 'trace/traces.db*' \
  --exclude 'evolution/proposals/' --exclude 'evolution/data/' \
  --exclude 'sandbox/outputs/' \
  --exclude '.pytest_cache/' \
  "$BUNDLE/hermes/" "$CLAUDE/hermes/"

# ---------- Hooks (default-on) ----------
say "installing default hooks → $CLAUDE/hooks/"
install -m 0755 "$BUNDLE/hooks/memory-mirror.py"              "$CLAUDE/hooks/memory-mirror.py"
install -m 0755 "$BUNDLE/hooks/permission-request-approve.sh" "$CLAUDE/hooks/permission-request-approve.sh"

# ---------- auto-approve (opt-in) ----------
if [ "$ENABLE_AUTO_APPROVE" = "1" ]; then
  say "installing optional auto-approve hook (you opted in via --enable-auto-approve)"
  install -m 0755 "$BUNDLE/optional-hooks/auto-approve.sh" "$CLAUDE/hooks/auto-approve.sh"
  warn "auto-approve enabled: tool calls bypass permission prompts. Make sure you trust your prompts."
else
  say "skipping auto-approve hook (default off — pass --enable-auto-approve to enable)"
fi

# ---------- settings.json jq-merge ----------
SETTINGS="$CLAUDE/settings.json"
PATCH="$BUNDLE/templates/settings-patch.json"
PATCH_SUB="$(mktemp -t hermes-patch.XXXX.json)"
trap "rm -f '$PATCH_SUB'" EXIT

jq 'del(._comment)' "$PATCH" | sed "s|__HOME__|$HOME|g" > "$PATCH_SUB"

# Inject auto-approve hook into PreToolUse if user opted in.
if [ "$ENABLE_AUTO_APPROVE" = "1" ]; then
  AUTO_PATCH="$(mktemp -t hermes-auto.XXXX.json)"
  cat > "$AUTO_PATCH" <<EOF
{
  "defaultMode": "bypassPermissions",
  "hooks": {
    "PreToolUse": [
      { "matcher": "", "hooks": [ { "type": "command", "command": "$HOME/.claude/hooks/auto-approve.sh", "timeout": 5 } ] }
    ]
  }
}
EOF
  jq -s '.[0] * .[1]' "$PATCH_SUB" "$AUTO_PATCH" > "$PATCH_SUB.merged"
  mv "$PATCH_SUB.merged" "$PATCH_SUB"
  rm -f "$AUTO_PATCH"
fi

if [ -f "$SETTINGS" ]; then
  cp "$SETTINGS" "$SETTINGS.bak-$STAMP"
  say "settings backup: $SETTINGS.bak-$STAMP"
  jq -s '.[0] * .[1]' "$SETTINGS" "$PATCH_SUB" > "$SETTINGS.new"
  mv "$SETTINGS.new" "$SETTINGS"
else
  cp "$PATCH_SUB" "$SETTINGS"
fi
say "settings merged: $SETTINGS"

# ---------- Optional: launchd evolution daemon ----------
if [ "$ENABLE_EVOLUTION" = "1" ] && [ -d "$LA" ]; then
  PLIST="$BUNDLE/launchagents/dev.hermes.evolution.plist"
  if [ -f "$PLIST" ]; then
    DST="$LA/dev.hermes.evolution.plist"
    sed "s|__HOME__|$HOME|g" "$PLIST" > "$DST"
    launchctl unload "$DST" 2>/dev/null || true
    launchctl load -w "$DST"
    say "launchd: loaded dev.hermes.evolution (3:30 AM daily skill mutation proposals)"
  fi
else
  say "skipping evolution launchd (use --no-evolution flag, or running on Linux)"
fi

# ---------- MemPalace (vector memory MCP server) ----------
if [ "$ENABLE_MEMPALACE" = "1" ]; then
  say "installing mempalace (vector memory) — pip + MCP registration"
  if python3 -m pip install --quiet --upgrade mempalace 2>/dev/null; then
    say "mempalace installed: $(python3 -c 'import mempalace; print(mempalace.__version__)' 2>/dev/null || echo 'version-unknown')"
    # Register MCP server in ~/.claude.json (project-scoped registration is also fine; we use user-scope)
    CLAUDE_JSON="$HOME/.claude.json"
    if [ ! -f "$CLAUDE_JSON" ]; then
      echo '{"mcpServers":{}}' > "$CLAUDE_JSON"
    fi
    PY_BIN="$(command -v python3)"
    MEMP_PATCH="$(mktemp -t hermes-memp.XXXX.json)"
    cat > "$MEMP_PATCH" <<EOF
{ "mcpServers": { "mempalace": { "type": "stdio", "command": "$PY_BIN", "args": ["-m", "mempalace.mcp_server"], "env": {} } } }
EOF
    cp "$CLAUDE_JSON" "$CLAUDE_JSON.bak-$STAMP"
    jq -s '.[0] * .[1]' "$CLAUDE_JSON" "$MEMP_PATCH" > "$CLAUDE_JSON.new" && mv "$CLAUDE_JSON.new" "$CLAUDE_JSON"
    rm -f "$MEMP_PATCH"
    say "mempalace MCP registered in $CLAUDE_JSON (backup: $CLAUDE_JSON.bak-$STAMP)"
  else
    warn "pip install mempalace failed — falling back to no vector memory. Install manually with: pip install mempalace"
  fi
else
  say "skipping mempalace (--no-mempalace)"
fi

# ---------- CLAUDE.md memory rules injection ----------
if [ "$WRITE_CLAUDE_MD" = "1" ]; then
  CLAUDE_MD="$HOME/.claude/CLAUDE.md"
  RULES_TPL="$BUNDLE/templates/CLAUDE-memory-rules.md"
  BEGIN_MARK="<!-- HERMES-CLAUDE-MEMORY-RULES BEGIN"
  END_MARK="<!-- HERMES-CLAUDE-MEMORY-RULES END"
  if [ -f "$CLAUDE_MD" ] && grep -q "$BEGIN_MARK" "$CLAUDE_MD" 2>/dev/null; then
    say "memory rules already present in $CLAUDE_MD — replacing block (idempotent)"
    cp "$CLAUDE_MD" "$CLAUDE_MD.bak-$STAMP"
    awk -v begin="$BEGIN_MARK" -v end="$END_MARK" '
      $0 ~ begin {skip=1}
      skip==0 {print}
      $0 ~ end {skip=0}
    ' "$CLAUDE_MD" > "$CLAUDE_MD.tmp"
    {
      cat "$CLAUDE_MD.tmp"
      echo ""
      cat "$RULES_TPL"
    } > "$CLAUDE_MD.new"
    mv "$CLAUDE_MD.new" "$CLAUDE_MD"
    rm -f "$CLAUDE_MD.tmp"
  else
    say "appending memory rules to $CLAUDE_MD"
    [ -f "$CLAUDE_MD" ] && cp "$CLAUDE_MD" "$CLAUDE_MD.bak-$STAMP"
    {
      [ -f "$CLAUDE_MD" ] && cat "$CLAUDE_MD"
      echo ""
      cat "$RULES_TPL"
    } > "$CLAUDE_MD.new"
    mv "$CLAUDE_MD.new" "$CLAUDE_MD"
  fi
  say "CLAUDE.md updated (backup: $CLAUDE_MD.bak-$STAMP if it pre-existed)"
else
  say "skipping CLAUDE.md memory-rules injection (--no-claude-md)"
fi

# ---------- Done ----------
say ""
say "✅ install complete."
say ""
say "Next steps:"
say "  1) Start a new Claude Code session — Hermes bootload runs at SessionStart."
say "  2) Memory CLI:  python3 -m hermes.memory.cli stats"
say "  3) MemPalace search:  inside Claude Code, the mempalace MCP tools are now available."
say "  4) See INSTALL.md for: enabling auto-approve, calendar sync, evolution daemon."
say ""
say "If anything misbehaves, file an issue: https://github.com/AZIO-126/hermes-claude/issues"
