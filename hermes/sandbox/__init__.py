"""Sandbox benchmark harness for Hermes-native vs original skill-based stacks.

Entry points:
    python -m hermes.sandbox.runner run-all
    python -m hermes.sandbox.runner run <scenario_name>

Zero-dollar guarantee: every ``claude --print`` invocation is routed to
``hermes/sandbox/shim/shared_mock_claude.py`` via ``HERMES_CLAUDE_CMD``.
"""
