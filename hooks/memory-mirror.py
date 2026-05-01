#!/usr/bin/env python3
"""PostToolUse hook — mirror auto-memory md files into Hermes SQLite.

When Claude writes/edits a file under one of the auto-memory md locations, read
the frontmatter, map `type` to a Hermes `raw_memory.kind`, and append the body
to Hermes SQLite so the next session's bootload sees it.

Stdin contract (Claude Code hook payload):
  {"tool_name": "Write"|"Edit"|"MultiEdit",
   "tool_input": {"file_path": "/abs/path/to/memory.md", ...},
   "tool_response": {...}}

Silent on success. Any error is swallowed — this hook MUST NOT block tool use.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path


HERMES_ROOT = Path(os.environ.get("HERMES_ROOT", "/Users/yanghaobo/.claude"))

# Paths that contain auto-memory md files. Matched against absolute file_path.
MEMORY_DIR_PATTERNS = [
    re.compile(r"/\.claude/projects/[^/]+/memory/[^/]+\.md$"),
    re.compile(r"/_claude-memory/memory/[^/]+\.md$"),
]

# Skip the index file — it's a ToC, not a memory entry.
INDEX_BASENAMES = {"MEMORY.md", "memory.md"}

# memory-type frontmatter -> Hermes raw_memory.kind
TYPE_TO_KIND = {
    "feedback": "preference",
    "user": "user_profile",
    "project": "project_state",
    "reference": "fact",
    "fact": "fact",
    "skill_note": "skill_note",
    "error_resolution": "error_resolution",
    "episodic": "episodic",
    "preference": "preference",
}

FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.DOTALL)
FIELD_RE = re.compile(r"^([a-zA-Z_][\w-]*)\s*:\s*(.+?)\s*$", re.MULTILINE)

# Cap appended content to keep memory table readable. 3000 chars is well above
# the ~1500-char average feedback memory but still survives in bootload budget.
MAX_CONTENT = 3000


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    m = FRONTMATTER_RE.match(text)
    if not m:
        return {}, text
    front, body = m.group(1), m.group(2)
    fields = {k.lower(): v for k, v in FIELD_RE.findall(front)}
    return fields, body


def _mirror(file_path: str) -> None:
    p = Path(file_path)
    if p.name in INDEX_BASENAMES:
        return
    if not any(pat.search(str(p)) for pat in MEMORY_DIR_PATTERNS):
        return
    if not p.exists():
        return
    try:
        text = p.read_text(encoding="utf-8")
    except Exception:
        return

    fields, body = _parse_frontmatter(text)
    mem_type = (fields.get("type") or "").lower().strip().strip('"').strip("'")
    kind = TYPE_TO_KIND.get(mem_type)
    if not kind:
        return

    name = (fields.get("name") or p.stem).strip().strip('"').strip("'")
    # Body becomes the content. Prepend the memory's name so FTS can find it.
    content = f"{name}\n\n{body.strip()}"
    if len(content) > MAX_CONTENT:
        content = content[:MAX_CONTENT]

    # Use upsert-by-source_file so editing an md replaces its prior row(s)
    # instead of accumulating stale copies. Non-md memories (no source_file)
    # still go through `append` elsewhere — this hook only touches md.
    import subprocess

    env = os.environ.copy()
    env.setdefault("PYTHONPATH", str(HERMES_ROOT))
    try:
        subprocess.run(
            [
                "/opt/anaconda3/bin/python3",
                "-m",
                "hermes.memory.cli",
                "upsert-source",
                "--kind",
                kind,
                "--content",
                content,
                "--source-file",
                str(p),
                "--meta",
                json.dumps({"source_file": str(p), "memory_name": name}),
            ],
            env=env,
            check=False,
            timeout=4,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    tool_name = payload.get("tool_name") or ""
    if tool_name not in {"Write", "Edit", "MultiEdit"}:
        return 0
    tool_input = payload.get("tool_input") or {}
    file_path = tool_input.get("file_path")
    if not isinstance(file_path, str):
        return 0
    try:
        _mirror(file_path)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
