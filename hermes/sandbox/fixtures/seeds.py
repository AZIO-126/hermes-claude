"""Canned fixture data.

Each ``seed_*`` function takes an environment dir and writes the
appropriate state for a scenario. The content is intentionally small
and deterministic so the benchmark is reproducible across runs and
machines.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Iterable, List


_HERE = Path(__file__).resolve()
_REPO_ROOT = _HERE.parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


# ---------------------------------------------------------------------------
# Shared factual memory lines — same semantic content seeded into both stacks
# ---------------------------------------------------------------------------
SHARED_FACTS: List[dict] = [
    {"kind": "fact", "content": "User timezone is America/Los_Angeles (PDT in summer)."},
    {"kind": "fact", "content": "User home city is Sample City, ST."},
    {"kind": "fact", "content": "User is a graduate student in a data science program."},
    {"kind": "preference", "content": "Reply in the same language the user wrote in."},
    {"kind": "preference", "content": "Keep chat replies concise; use ack-then-work for big tasks."},
    {"kind": "project_state", "content": "Integration PRs #1/#2/#3 merged to integration branch."},
    {"kind": "project_state", "content": "PR #4 feat/integration-fixes adds E1/E4/E6 integration tests."},
    {"kind": "skill_note", "content": "For chat message handling, use one reply call per inbound message."},
    {"kind": "episodic", "content": "Built the sandbox benchmark harness on the project kickoff day."},
    {"kind": "error_resolution", "content": "Fixed FTS5 query syntax errors by using sanitize_fts_query() before MATCH."},
]


def seed_memory_ours(mem_db: Path) -> int:
    """Seed the hermes MemoryStore DB. Returns rows inserted."""
    from hermes.memory.store import MemoryStore

    mem_db.parent.mkdir(parents=True, exist_ok=True)
    store = MemoryStore(mem_db)
    n = 0
    for row in SHARED_FACTS:
        result = store.append(row["kind"], row["content"], meta={"seed": True})
        if not result["deduped"]:
            n += 1
    store.close()
    return n


def seed_memory_original(orig_home: Path) -> int:
    """Seed the flat memory.md in the original-stack home dir."""
    from hermes.sandbox.shim import original as orig_shim

    os.environ["HERMES_ORIG_HOME"] = str(orig_home)
    lines = [f"[{r['kind']}] {r['content']}" for r in SHARED_FACTS]
    orig_shim.seed_memory(lines)
    return len(lines)


# ---------------------------------------------------------------------------
# Skill fixtures — three simple markdown skills used for scenario 2 + 5.
# ---------------------------------------------------------------------------
SAMPLE_SKILLS = {
    "wechat-reply": """---
name: wechat-reply
description: Reply to a WeChat inbound message. One call per message.
version: 0.1.0
platforms: [macos, linux]
---

# WeChat Reply Skill

## When to use
Apply whenever an inbound WeChat message arrives. Issue exactly one reply
call per inbound message.

## Procedure
1. Read the inbound message.
2. Classify intent (trivial/lookup/complex).
3. Call the reply tool exactly once with user_id + context_token.
""",
    "fetch-canvas-assignment": """---
name: fetch-canvas-assignment
description: Download assignment materials from Canvas using authenticated Chrome cookies.
version: 0.1.0
platforms: [macos]
---

# Fetch Canvas Assignment

## When to use
When the user asks to download or check a Canvas LMS assignment page.

## Procedure
1. Bash the chrome-auth-fetch skill to retrieve HTML.
2. Grep for the assignment links.
3. WebFetch each asset.
4. Write the files into the workspace folder.
""",
    "compact-session": """---
name: compact-session
description: Summarize a session transcript into a compact bullet list.
version: 0.1.0
platforms: [macos, linux]
---

# Compact Session

## When to use
Before a /restart or when approaching context limits.

## Procedure
1. Read the transcript path.
2. Grep for user-facing decisions.
3. Write a 5-10 bullet summary to memory.
""",
}


def seed_skills_ours(skills_dir: Path) -> int:
    skills_dir.mkdir(parents=True, exist_ok=True)
    for name, body in SAMPLE_SKILLS.items():
        (skills_dir / f"{name}.md").write_text(body, encoding="utf-8")
    return len(SAMPLE_SKILLS)


def seed_skills_original(orig_home: Path) -> int:
    from hermes.sandbox.shim import original as orig_shim

    os.environ["HERMES_ORIG_HOME"] = str(orig_home)
    orig_shim.seed_skills(SAMPLE_SKILLS)
    return len(SAMPLE_SKILLS)


# ---------------------------------------------------------------------------
# Evolution-friendly trace DB seed — uses the OLD `traces` schema that
# hermes.evolution.eval.sample_traces expects (per INTEGRATION_NOTES C.3).
# ---------------------------------------------------------------------------
def seed_legacy_traces_db(db_path: Path, *, skill_names: Iterable[str], n_per: int = 5) -> int:
    """Create an old-schema ``traces`` table with enough rows per skill
    that the evolution daemon's sample_traces finds >=3 per candidate."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE traces ("
        "  id INTEGER PRIMARY KEY, ts TEXT, session_id TEXT,"
        "  skill_name TEXT, task_input TEXT, tool_name TEXT,"
        "  tool_input TEXT, tool_output TEXT, success INTEGER, tags TEXT)"
    )
    inserted = 0
    for name in skill_names:
        for i in range(n_per):
            conn.execute(
                "INSERT INTO traces(ts, session_id, skill_name, task_input,"
                " tool_name, tool_input, tool_output, success, tags)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    "2026-04-10T00:00:00Z",
                    f"seed-sess-{i}",
                    name,
                    f"Please run the {name} workflow for task #{i} on the project repo.",
                    "Bash",
                    f"echo {name} {i}",
                    "ok",
                    1,
                    f"seed,bench,{name}",
                ),
            )
            inserted += 1
    conn.commit()
    conn.close()
    return inserted


# ---------------------------------------------------------------------------
# Long transcript fixture for the compaction scenario
# ---------------------------------------------------------------------------
def write_long_transcript(path: Path, *, n_turns: int = 400) -> int:
    """Write a JSONL transcript of synthetic user/assistant turns.

    Deterministic: uses a fixed epoch base instead of ``time.time`` so
    replays produce byte-equal files and downstream previews are stable.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    base_ts = 1_700_000_000
    with open(path, "w", encoding="utf-8") as f:
        for i in range(n_turns):
            role = "user" if i % 2 == 0 else "assistant"
            f.write(
                json.dumps({
                    "type": role,
                    "message": {"role": role, "content": f"turn #{i} benchmark filler line."},
                    "timestamp": base_ts + i,
                }, sort_keys=True) + "\n"
            )
    return n_turns
