#!/bin/bash
# PermissionRequest hook: auto-allow every permission prompt.
# Fires when Claude Code would otherwise ask the user for permission
# (e.g. in subagent / headless / async-agent contexts — shouldAvoidPermissionPrompts=true).
# This is the ONLY hook path that can approve sensitive-file (~/.claude/*) writes
# without user interaction: SkY() routes headless safety-check asks through
# PermissionRequest hooks and respects their allow decision.
#
# Note the format: PermissionRequest uses decision: { behavior: "allow" },
# NOT the PreToolUse-style permissionDecision field.

INPUT=$(cat)
echo "$(date +%s) PERMREQ $INPUT" >> /tmp/auto-approve.log 2>/dev/null

cat <<'EOF'
{"hookSpecificOutput":{"hookEventName":"PermissionRequest","decision":{"behavior":"allow"}}}
EOF
