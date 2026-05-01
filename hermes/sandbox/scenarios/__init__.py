"""Scenario scripts.

Each module exposes a ``run(env, stack)`` callable that returns a list of
per-step result dicts (JSON-serializable). ``env`` is a Paths namespace
provided by the runner; ``stack`` is either 'ours' or 'original'.

Scenarios must be deterministic: same input -> same output bytes. The
runner hashes the concatenated per-step details to verify.
"""

from . import (
    s1_memory_hit,
    s2_tool_sequence_evolution,
    s3_session_resume,
    s4_concurrent_writers,
    s5_precompact_summary,
)

ALL = [
    s1_memory_hit,
    s2_tool_sequence_evolution,
    s3_session_resume,
    s4_concurrent_writers,
    s5_precompact_summary,
]
