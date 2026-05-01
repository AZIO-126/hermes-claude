#!/usr/bin/env python3
"""PreCompact hook — flush buffered traces + opportunistic rotation.

Claude Code compacts context periodically. We use that lifecycle
signal to:

1. Close any module-level SQLite handle (flushes WAL).
2. Rotate the current JSONL file if it is > 80% of threshold — this
   keeps the primary file small enough to survive the compact without
   a burst write landing on a rotating boundary.

We intentionally do NOT perform trace-content compression here — that
belongs to the external evolution daemon (subagent C). See SPEC §10.

Hermes reference: the trajectory compressor (`trajectory_compressor.py`)
is structurally analogous but much more ambitious; our PreCompact
handler is deliberately narrow.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from hermes.trace.hooks._runner import run_hook
from hermes.trace.store import ROTATE_THRESHOLD_BYTES, TraceStore


def body(payload: Dict[str, Any], store: TraceStore) -> Optional[str]:
    try:
        current = store.current_jsonl()
        if current.exists():
            size = current.stat().st_size
            # Proactively rotate if > 80 % of threshold.
            if size >= int(ROTATE_THRESHOLD_BYTES * 0.8):
                store._rotate(current)  # pragma: no cover — size-gated
    except Exception as e:
        store.log_error("pre_compact.rotate", e)

    # WAL flush: close the connection; the next hook will reopen.
    try:
        store.close()
    except Exception as e:
        store.log_error("pre_compact.close", e)
    return None


if __name__ == "__main__":
    run_hook(body, "pre_compact")
