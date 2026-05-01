"""Shared hook entry-point scaffolding.

Every hook:

1. Reads stdin (Claude Code payload).
2. Calls ``body(payload, store)``.
3. On ANY exception, logs to the sidecar and exits 0 with empty stdout.
4. Prints stdout (if body returned a string) and exits 0.

Hermes reference: the hook pattern mirrors Hermes'
``_spawn_background_review`` wrapping
(``run_agent.py:2398-2462``), which similarly swallows exceptions so
that background reviews never crash the main loop.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Optional

# When this file is executed directly as a hook script (not through the
# package), ``hermes`` may not yet be on sys.path. Add the worktree or
# user-installed location so imports resolve.
_THIS = Path(__file__).resolve()


def _bootstrap_path() -> None:
    # Expected layout: <root>/hermes/trace/hooks/_runner.py → add <root>
    candidates = [
        _THIS.parents[3],  # worktree root
        Path(os.environ.get("HERMES_ROOT", "")) if os.environ.get("HERMES_ROOT") else None,
        Path.home() / ".claude",
    ]
    for c in candidates:
        if c and c.is_dir() and str(c) not in sys.path:
            sys.path.insert(0, str(c))


_bootstrap_path()


from hermes.trace.store import TraceStore, default_trace_home  # noqa: E402


def read_payload() -> Dict[str, Any]:
    data = sys.stdin.read()
    if not data.strip():
        return {}
    return json.loads(data)


def run_hook(
    body: Callable[[Dict[str, Any], TraceStore], Optional[str]],
    where: str,
) -> None:
    """Execute the hook body, converting all errors to exit 0."""
    store: Optional[TraceStore] = None
    try:
        store = TraceStore(default_trace_home())
    except BaseException as e:  # noqa: BLE001 — see SPEC §9
        # If we cannot even construct the store, we still need to exit 0.
        sys.stderr.write(f"[hermes.trace] init failed: {e!r}\n")
        sys.exit(0)

    try:
        payload = read_payload()
    except BaseException as e:  # noqa: BLE001
        try:
            store.log_error(f"{where}.read_payload", e)
        except Exception:
            pass
        sys.exit(0)

    try:
        out = body(payload, store)
    except BaseException as e:  # noqa: BLE001
        try:
            store.log_error(where, e)
        except Exception:
            pass
        sys.exit(0)
    finally:
        try:
            store.close()
        except Exception:
            pass

    if out:
        try:
            sys.stdout.write(out)
            if not out.endswith("\n"):
                sys.stdout.write("\n")
            sys.stdout.flush()
        except BaseException:
            pass
    sys.exit(0)


__all__ = ["read_payload", "run_hook"]
