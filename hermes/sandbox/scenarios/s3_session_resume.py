"""Scenario 3 — session resume after /restart: memory bootload fidelity.

Ours: seed memory store, call bootloader.emit_hook_output, verify that a
second call (simulating a new session) emits BYTE-IDENTICAL payload.

Original: seed memory.md, re-read file. Fidelity check = byte-equal
content. Different contract but directly comparable for a determinism
assertion.

Measured: payload_chars, hit count, wall_ms, and a determinism flag
(two sequential calls produce equal bytes).
"""

from __future__ import annotations

from hashlib import sha256
from typing import List

from hermes.sandbox.fixtures import seeds
from hermes.sandbox.shim import ours, original


NAME = "s3_session_resume"
DESCRIPTION = "Bootload fidelity — byte-equal across two calls."


def run(env, stack: str) -> List[dict]:
    results: List[dict] = []
    if stack == "ours":
        seeds.seed_memory_ours(env.mem_db)
        r1 = ours.bootload(session_id="s3-ours-a")
        r2 = ours.bootload(session_id="s3-ours-b")
        eq = r1.detail["payload_preview"] == r2.detail["payload_preview"]
        r1.detail["deterministic_replay"] = eq
        r2.detail["deterministic_replay"] = eq
        results.extend([r1.to_jsonable(), r2.to_jsonable()])
    elif stack == "original":
        seeds.seed_memory_original(env.orig_home)
        r1 = original.bootload(session_id="s3-orig-a")
        r2 = original.bootload(session_id="s3-orig-b")
        eq = r1.detail["payload_preview"] == r2.detail["payload_preview"]
        r1.detail["deterministic_replay"] = eq
        r2.detail["deterministic_replay"] = eq
        results.extend([r1.to_jsonable(), r2.to_jsonable()])
    else:
        raise ValueError(f"unknown stack: {stack}")
    return results
