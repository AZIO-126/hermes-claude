#!/bin/bash
# Cron wrapper for the evolution daemon.
#
# macOS-compatible: does NOT use the `timeout` binary (not shipped on macOS).
# Wall-clock enforcement is done inside Python via Budget.max_seconds and
# per-call subprocess.run(timeout=...).
#
# Default crontab line (edit ~/.crontab or run `crontab -e`):
#   0 3 * * * HERMES_CLAUDE_CMD=claude /private/tmp/claude-work-C/hermes/evolution/cron.sh >> ~/.claude/logs/evolution.log 2>&1
#
# After integration (A+B+C merged), the path becomes:
#   0 3 * * * HERMES_CLAUDE_CMD=claude ~/.claude/hermes/evolution/cron.sh >> ~/.claude/logs/evolution.log 2>&1

set -u  # undefined vars are errors
# Do NOT `set -e` — we want the trap to run cleanly on any exit.

LOCK_FILE="${HERMES_EVOLUTION_LOCK:-/tmp/hermes-evolution.lock}"
STATE_FILE="${HERMES_EVOLUTION_STATE:-/tmp/hermes-evolution-state.json}"
LOG_DIR="${HOME}/.claude/logs"
CALL_LOG="${HERMES_EVOLUTION_CALL_LOG:-/tmp/hermes-evolution-calls.jsonl}"

# Resolve the repo root: directory two levels above this script.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

mkdir -p "${LOG_DIR}" 2>/dev/null || true

# Lock: atomic file creation. Skip run if lock exists.
if [ -e "${LOCK_FILE}" ]; then
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] evolution-daemon: lock present (${LOCK_FILE}); skipping run" >&2
    exit 0
fi

# Cleanup lock on any exit (normal, error, signal).
cleanup() {
    rm -f "${LOCK_FILE}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

# Acquire lock with PID for debug.
echo "$$" > "${LOCK_FILE}"

echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] evolution-daemon: starting run, repo=${REPO_ROOT}" >&2

export PYTHONPATH="${REPO_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"

# Default budget: 200k token proxy, 1200s wall, 500 calls.
# Override by setting HERMES_EVOLUTION_BUDGET in the cron environment.
BUDGET="${HERMES_EVOLUTION_BUDGET:-tokens=200000,time=1200,calls=500}"

python3 -m hermes.evolution.cli run \
    --budget "${BUDGET}" \
    --log "${CALL_LOG}" \
    --trace-db "${HOME}/.claude/hermes/trace/traces.db" \
    --timeout 30.0 \
    --max-skills 20

EXIT_CODE=$?

echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] evolution-daemon: exit code ${EXIT_CODE}" >&2
exit "${EXIT_CODE}"
