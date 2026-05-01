"""Hermes Memory MCP — cross-session persistent memory for Claude Code.

A stdlib-only implementation of a 4-layer memory system inspired by
Hermes Agent (https://github.com/hermes-agent/hermes). Provides:

  - SQLite FTS5-backed raw memory store (`store.MemoryStore`)
  - Offline compaction via `claude --print` subprocess (`compact`)
  - MCP stdio server (`server`) exposing search/append/recent/stats
  - SessionStart bootloader (`bootloader`) emitting frozen context payload

See hermes/memory/SPEC.md for the architecture.
"""

__version__ = "0.1.0"
