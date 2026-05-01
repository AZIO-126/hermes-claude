"""Budget tracker for `claude --print` invocations.

Three independent caps. Over-budget on any one = BudgetExceeded.

Token proxy: stdlib has no tokenizer. We use `chars / 4` as a stable proxy.
Good enough for preventing runaway cost; not an exact token count.

Wall clock: monotonic seconds across all subprocess calls routed through
Budget.charge(). The caller times the subprocess and reports `seconds`.

Call count: hard ceiling on number of claude --print invocations regardless
of prompt size. Guards against prompt-length underestimation.

Reference: Hermes does not enforce a per-run budget (it leans on DSPy
optimizer's internal budget + Anthropic API cost). We enforce it at the
Python layer because `claude --print` has no billing surface we can
introspect. See SPEC.md §9.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


class BudgetExceeded(Exception):
    """Raised by Budget.check() when any cap is exceeded.

    The daemon catches this at the top level, writes partial state, exits 0.
    """

    def __init__(self, reason: str, snapshot: dict):
        super().__init__(reason)
        self.reason = reason
        self.snapshot = snapshot


@dataclass
class Budget:
    """Cost-discipline tracker.

    Args:
        max_tokens: hard cap on (prompt_len + response_len) // 4 summed across
            all charges. 0 means no cap (not recommended).
        max_seconds: hard cap on accumulated subprocess wall time.
        max_calls: hard cap on number of charges.
        log_path: optional path to append JSONL call log. None = no log.
    """

    max_tokens: int = 200_000
    max_seconds: float = 1200.0
    max_calls: int = 500
    log_path: Optional[Path] = None

    tokens_used: int = field(default=0, init=False)
    seconds_used: float = field(default=0.0, init=False)
    calls_made: int = field(default=0, init=False)
    started_at: float = field(default_factory=time.monotonic, init=False)

    def charge(
        self,
        *,
        prompt_len: int,
        response_len: int,
        seconds: float,
        op: str = "unknown",
        skill: str = "",
    ) -> None:
        """Record a completed `claude --print` call and optionally log it.

        Does NOT raise — charging is always accepted. Call check() separately
        before the NEXT allocation to see if budget is exhausted.
        """
        if prompt_len < 0 or response_len < 0 or seconds < 0:
            raise ValueError(
                f"charge requires non-negative args, got "
                f"prompt_len={prompt_len}, response_len={response_len}, seconds={seconds}"
            )
        tokens = (prompt_len + response_len) // 4
        self.tokens_used += tokens
        self.seconds_used += seconds
        self.calls_made += 1

        if self.log_path is not None:
            entry = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "op": op,
                "skill": skill,
                "prompt_len": prompt_len,
                "response_len": response_len,
                "tokens_proxy": tokens,
                "wall_s": round(seconds, 3),
            }
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.log_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(entry) + "\n")
            except OSError:
                # Logging must never break the daemon. Silently skip.
                pass

    def check(self) -> None:
        """Raise BudgetExceeded if any cap is hit or exceeded.

        Call before each new allocation (mutation, judge call, simulation).
        """
        snap = self.snapshot()
        if self.max_tokens and self.tokens_used >= self.max_tokens:
            raise BudgetExceeded(
                f"token cap hit: {self.tokens_used}/{self.max_tokens}", snap
            )
        if self.max_seconds and self.seconds_used >= self.max_seconds:
            raise BudgetExceeded(
                f"time cap hit: {self.seconds_used:.1f}/{self.max_seconds:.1f}s", snap
            )
        if self.max_calls and self.calls_made >= self.max_calls:
            raise BudgetExceeded(
                f"call cap hit: {self.calls_made}/{self.max_calls}", snap
            )

    def remaining(self) -> dict:
        """How much budget is left, as a snapshot dict."""
        return {
            "tokens_remaining": max(0, self.max_tokens - self.tokens_used),
            "seconds_remaining": max(0.0, self.max_seconds - self.seconds_used),
            "calls_remaining": max(0, self.max_calls - self.calls_made),
        }

    def is_soft_exhausted(self, threshold: float = 0.8) -> bool:
        """True iff any axis is at or beyond `threshold` fraction of cap.

        Used by daemon to decide "don't start a new skill" without aborting
        in-progress work. Default 80%.
        """
        if self.max_tokens and self.tokens_used >= threshold * self.max_tokens:
            return True
        if self.max_seconds and self.seconds_used >= threshold * self.max_seconds:
            return True
        if self.max_calls and self.calls_made >= threshold * self.max_calls:
            return True
        return False

    def snapshot(self) -> dict:
        """Current state; safe to serialize."""
        return {
            "tokens_used": self.tokens_used,
            "max_tokens": self.max_tokens,
            "seconds_used": round(self.seconds_used, 3),
            "max_seconds": self.max_seconds,
            "calls_made": self.calls_made,
            "max_calls": self.max_calls,
            "wall_since_start_s": round(time.monotonic() - self.started_at, 3),
        }
