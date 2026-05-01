"""Hermes Trace + Nudge subsystem.

Turns Claude Code lifecycle hooks into a persistent, queryable trace
log (JSONL + SQLite) and emits Nudges that mimic Hermes'
``_iters_since_skill`` flow (see ``run_agent.py:1209, 1331, 11318``).
"""

__version__ = "0.1.0"
