"""Sandbox shim package.

Exposes two adapters that run identical scenario inputs against two
implementations:

* ``ours`` — the Hermes-native stack (memory MCP + trace hooks + evolution).
* ``original`` — a faithful re-implementation of the pre-refactor
  skill-based workflow (markdown skill files + flat memory.md + grep).

Both route every ``claude --print`` call through ``shared_mock_claude.py``
so dollar spend is guaranteed to be zero.
"""
