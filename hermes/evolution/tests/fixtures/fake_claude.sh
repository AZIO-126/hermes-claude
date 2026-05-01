#!/bin/bash
# Canned-response fake `claude --print` for subprocess mocking.
#
# Behavior:
# - If $FAKE_CLAUDE_RESPONSE_FILE is set, cat that file and exit 0.
# - Else if $FAKE_CLAUDE_RESPONSE is set, echo it and exit 0.
# - Else if $FAKE_CLAUDE_EXIT_CODE is set, exit with that code (stdout empty).
# - Else if $FAKE_CLAUDE_SLEEP is set, sleep that many seconds before responding.
# - Default: echo "MOCK_OUTPUT" and exit 0.
#
# Tests set HERMES_CLAUDE_CMD=/path/to/this/script.

if [ -n "$FAKE_CLAUDE_SLEEP" ]; then
    sleep "$FAKE_CLAUDE_SLEEP"
fi

if [ -n "$FAKE_CLAUDE_EXIT_CODE" ]; then
    exit "$FAKE_CLAUDE_EXIT_CODE"
fi

if [ -n "$FAKE_CLAUDE_RESPONSE_FILE" ]; then
    cat "$FAKE_CLAUDE_RESPONSE_FILE"
    exit 0
fi

if [ -n "$FAKE_CLAUDE_RESPONSE" ]; then
    printf '%s' "$FAKE_CLAUDE_RESPONSE"
    exit 0
fi

echo "MOCK_OUTPUT"
exit 0
