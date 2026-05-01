"""Single choke point for `claude --print` invocations.

All mutate/judge/simulate calls go through run_claude(). Tests redirect by
setting HERMES_CLAUDE_CMD to a canned-response shell script.

Reference: the underlying binary's non-interactive mode is documented at
`claude --help`. We pipe the prompt via stdin (--append-system-prompt or
positional prompt vary; stdin is the simplest universal channel).
"""

from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass
from typing import Optional

DEFAULT_TIMEOUT = 60.0


@dataclass
class ClaudeCall:
    stdout: str
    stderr: str
    exit_code: int
    wall_seconds: float
    timed_out: bool = False


def resolve_claude_cmd(env_override: Optional[str] = None) -> list[str]:
    """Return the argv prefix to invoke. Respects HERMES_CLAUDE_CMD env var.

    Splits on whitespace so callers can set things like
    HERMES_CLAUDE_CMD="python /path/to/fake.py" (not just a binary).
    """
    cmd_str = env_override or os.environ.get("HERMES_CLAUDE_CMD", "claude")
    return cmd_str.split()


def run_claude(
    prompt: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    extra_args: Optional[list[str]] = None,
    env_override: Optional[str] = None,
) -> ClaudeCall:
    """Invoke claude --print with prompt on stdin. Never raises on non-zero
    exit — caller inspects .exit_code / .timed_out.

    Args:
        prompt: full prompt string piped to stdin.
        timeout: wall-clock seconds before subprocess is killed.
        extra_args: extra CLI args after `--print`.
        env_override: override for HERMES_CLAUDE_CMD (testing helper).

    Returns:
        ClaudeCall with stdout/stderr/exit_code/wall_seconds/timed_out.
    """
    argv = resolve_claude_cmd(env_override)
    # If the resolved command is the real `claude`, add --print. Fake scripts
    # can ignore it; claude accepts --print as well as -p.
    if argv and argv[-1].endswith("claude"):
        argv = argv + ["--print"]
    if extra_args:
        argv = argv + list(extra_args)

    start = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            input=prompt,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        elapsed = time.monotonic() - start
        return ClaudeCall(
            stdout=proc.stdout or "",
            stderr=proc.stderr or "",
            exit_code=proc.returncode,
            wall_seconds=elapsed,
            timed_out=False,
        )
    except subprocess.TimeoutExpired as e:
        elapsed = time.monotonic() - start
        return ClaudeCall(
            stdout=(e.stdout or b"").decode("utf-8", errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or ""),
            stderr=(e.stderr or b"").decode("utf-8", errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or ""),
            exit_code=124,  # convention: 124 = timeout
            wall_seconds=elapsed,
            timed_out=True,
        )
    except FileNotFoundError as e:
        elapsed = time.monotonic() - start
        return ClaudeCall(
            stdout="",
            stderr=f"claude binary not found: {e}",
            exit_code=127,
            wall_seconds=elapsed,
            timed_out=False,
        )
    except OSError as e:
        elapsed = time.monotonic() - start
        return ClaudeCall(
            stdout="",
            stderr=f"OSError invoking claude: {e}",
            exit_code=126,
            wall_seconds=elapsed,
            timed_out=False,
        )
