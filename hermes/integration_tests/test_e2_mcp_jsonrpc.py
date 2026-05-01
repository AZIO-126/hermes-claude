"""E2 — Memory MCP server: cross-process JSON-RPC round-trip.

Spawn ``python -m hermes.memory.cli serve`` as an ACTUAL subprocess —
not an import — and drive it through the same newline-delimited
JSON-RPC protocol Claude Code would use. This proves:

  * MCP handshake (``initialize`` → ``notifications/initialized``) works
    cross-process with env-var DB override.
  * ``tools/list`` advertises the four Hermes tools with valid JSON
    schemas (the client uses these for inputSchema validation).
  * ``memory_append`` persists a row visible to a completely separate
    process (reopens the DB to verify durability).
  * ``memory_search`` finds freshly-appended content via FTS5 within
    the same connection, and ranks a closer match ahead of a weaker
    one (sanity-check the ranking function).
  * ``memory_recent`` returns rows in DESC-ts order.
  * ``memory_stats`` shape matches ``Stats.to_dict()``.
  * Notifications (no ``id``) produce NO response line (protocol
    contract — sending a line back would wedge the client).
  * Malformed JSON → JSON-RPC parse error (-32700), server survives.
  * Unknown method → method-not-found error (-32601).
"""
from __future__ import annotations

import json
import os
import select
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

HERMES_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# Minimal MCP stdio client
# ---------------------------------------------------------------------------
class MCPClient:
    """Newline-delimited JSON-RPC client bound to a subprocess's stdio."""

    def __init__(self, proc: subprocess.Popen):
        self.proc = proc
        self._next_id = 1
        self._stderr_buf: List[str] = []
        # Drain stderr in the background so it can't block the child.
        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_thread.start()

    def _drain_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            self._stderr_buf.append(line)

    def send(self, method: str, params: Optional[Dict[str, Any]] = None, *, notify: bool = False) -> Optional[Dict[str, Any]]:
        assert self.proc.stdin is not None
        msg: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            msg["id"] = self._next_id
            self._next_id += 1
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        if notify:
            return None
        return self._read_response(expected_id=msg["id"])

    def send_raw(self, raw_bytes: bytes) -> Optional[str]:
        """Send raw bytes for protocol error tests."""
        assert self.proc.stdin is not None
        self.proc.stdin.write(raw_bytes.decode())
        self.proc.stdin.flush()
        return self._read_line()

    def _read_line(self, timeout: float = 5.0) -> Optional[str]:
        assert self.proc.stdout is not None
        # Wait for readability before calling readline() so a wedged server
        # can't block the test harness forever. The server writes one full
        # newline-terminated line per request, so once select reports data
        # available, readline returns without further blocking.
        ready, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not ready:
            raise TimeoutError(
                f"no response from MCP server within {timeout}s; "
                f"stderr={''.join(self._stderr_buf)!r}"
            )
        line = self.proc.stdout.readline()
        if not line:
            return None
        return line

    def _read_response(self, *, expected_id: int) -> Dict[str, Any]:
        line = self._read_line()
        if line is None:
            raise RuntimeError(
                f"server closed stdout; stderr={''.join(self._stderr_buf)!r}"
            )
        resp = json.loads(line)
        if resp.get("id") != expected_id:
            raise AssertionError(f"id mismatch: expected {expected_id}, got {resp!r}")
        return resp

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def _spawn_server(db_path: Path) -> MCPClient:
    env = {
        **os.environ,
        "HERMES_MEMORY_DB": str(db_path),
        "PYTHONPATH": str(HERMES_ROOT),
        "HERMES_LOG_LEVEL": "WARNING",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "hermes.memory.cli", "serve"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        bufsize=1,  # line-buffered
    )
    return MCPClient(proc)


def _tool_payload(resp: Dict[str, Any]) -> Dict[str, Any]:
    """Unwrap the MCP tools/call envelope back to the tool's raw payload."""
    assert "result" in resp, f"tool call errored: {resp!r}"
    content = resp["result"]["content"]
    assert content and content[0]["type"] == "text"
    return json.loads(content[0]["text"])


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
def test_e2_handshake_and_tools_list(tmp_path):
    db = tmp_path / "memory.db"
    client = _spawn_server(db)
    try:
        # initialize
        resp = client.send("initialize", {"protocolVersion": "2024-11-05"})
        assert "result" in resp
        r = resp["result"]
        assert r["protocolVersion"] == "2024-11-05"
        assert r["serverInfo"]["name"] == "hermes-memory"
        assert "tools" in r["capabilities"]

        # notifications/initialized -- no response expected
        client.send("notifications/initialized", notify=True)

        # tools/list
        resp = client.send("tools/list")
        tools = resp["result"]["tools"]
        names = {t["name"] for t in tools}
        assert names == {"memory_search", "memory_append", "memory_recent", "memory_stats"}
        # Every tool advertises an inputSchema
        for t in tools:
            assert "inputSchema" in t, f"{t['name']} missing inputSchema"
            assert t["inputSchema"].get("type") == "object"
    finally:
        client.close()


def test_e2_notification_produces_no_response(tmp_path):
    """A message with no `id` must NOT yield a response line -- if it
    did, every subsequent request would see an unexpected line and the
    client's read alignment would shift permanently.
    """
    db = tmp_path / "memory.db"
    client = _spawn_server(db)
    try:
        client.send("initialize", {"protocolVersion": "2024-11-05"})
        client.send("notifications/initialized", notify=True)

        # Immediately fire a request -- if the notification had generated
        # a phantom response, this call would see IT instead of our reply.
        resp = client.send("ping")
        assert resp.get("result") == {}
    finally:
        client.close()


def test_e2_append_search_recent_round_trip(tmp_path):
    db = tmp_path / "memory.db"
    client = _spawn_server(db)
    try:
        client.send("initialize", {"protocolVersion": "2024-11-05"})
        client.send("notifications/initialized", notify=True)

        # --- append ---
        resp = client.send("tools/call", {
            "name": "memory_append",
            "arguments": {
                "kind": "fact",
                "content": "user runs pytest with -xvs for debugging",
                "meta": {"source": "e2-test"},
            },
        })
        payload = _tool_payload(resp)
        assert payload["success"] is True
        assert payload.get("id")
        assert payload.get("deduped") is False
        appended_id = payload["id"]

        # --- dedup: appending identical content returns same id ---
        resp2 = client.send("tools/call", {
            "name": "memory_append",
            "arguments": {
                "kind": "fact",
                "content": "user runs pytest with -xvs for debugging",
            },
        })
        p2 = _tool_payload(resp2)
        assert p2["success"] is True
        assert p2.get("id") == appended_id
        assert p2.get("deduped") is True

        # --- search finds it ---
        resp3 = client.send("tools/call", {
            "name": "memory_search",
            "arguments": {"query": "pytest debugging", "k": 5},
        })
        p3 = _tool_payload(resp3)
        assert p3["success"] is True
        assert p3["count"] >= 1
        assert any("pytest" in r["content"] for r in p3["rows"])

        # --- recent returns newest-first ---
        # Append a second row so recent has an ordering decision to make.
        client.send("tools/call", {
            "name": "memory_append",
            "arguments": {"kind": "episodic", "content": "e2 just ran another append"},
        })
        resp4 = client.send("tools/call", {
            "name": "memory_recent",
            "arguments": {"limit": 10},
        })
        p4 = _tool_payload(resp4)
        assert p4["success"] is True
        assert p4["count"] >= 2
        ts_seq = [r["ts"] for r in p4["rows"]]
        assert ts_seq == sorted(ts_seq, reverse=True), f"recent not DESC by ts: {ts_seq}"

        # --- stats shape ---
        resp5 = client.send("tools/call", {
            "name": "memory_stats",
            "arguments": {},
        })
        p5 = _tool_payload(resp5)
        assert p5["success"] is True
        st = p5["stats"]
        for key in ("raw_count", "raw_uncompacted", "compacted_count", "db_size_bytes", "schema_version"):
            assert key in st, f"stats missing {key}: {st}"
        assert st["raw_count"] >= 2
    finally:
        client.close()


def test_e2_durability_across_processes(tmp_path):
    """Row appended via MCP is visible when a completely separate
    process opens the same DB -- proves the commit actually hit disk,
    not just the server's in-memory cache.
    """
    db = tmp_path / "memory.db"
    client = _spawn_server(db)
    try:
        client.send("initialize", {"protocolVersion": "2024-11-05"})
        client.send("notifications/initialized", notify=True)
        resp = client.send("tools/call", {
            "name": "memory_append",
            "arguments": {"kind": "fact", "content": "e2 durability marker alpha-7q"},
        })
        payload = _tool_payload(resp)
        assert payload["success"]
    finally:
        client.close()

    # Now a totally separate sqlite3 connection -- server is dead.
    conn = sqlite3.connect(db)
    rows = conn.execute(
        "SELECT content FROM raw_memory WHERE content LIKE ?",
        ("%alpha-7q%",),
    ).fetchall()
    conn.close()
    assert len(rows) == 1, f"expected 1 durable row, found {len(rows)}"


def test_e2_search_fts5_ranking(tmp_path):
    """Closer FTS match ranks higher than a weaker one."""
    db = tmp_path / "memory.db"
    client = _spawn_server(db)
    try:
        client.send("initialize", {"protocolVersion": "2024-11-05"})
        client.send("notifications/initialized", notify=True)

        corpus = [
            ("fact", "python is a programming language"),
            ("fact", "the quick brown fox jumps over the lazy dog"),
            ("skill_note", "python programming tips for performance tuning"),
            ("episodic", "cooking pasta tonight was fun"),
            ("fact", "golang is also a programming language"),
        ]
        for kind, content in corpus:
            client.send("tools/call", {
                "name": "memory_append",
                "arguments": {"kind": kind, "content": content},
            })

        resp = client.send("tools/call", {
            "name": "memory_search",
            "arguments": {"query": "python programming", "k": 5},
        })
        p = _tool_payload(resp)
        assert p["success"]
        hits = [r["content"] for r in p["rows"]]
        assert len(hits) >= 2, f"expected at least 2 python-matching rows; got {hits}"
        # The pasta row is NOT about python/programming — must not rank.
        assert not any("pasta" in h for h in hits[:3]), (
            f"FTS ranking leaked irrelevant row into top-3: {hits}"
        )
        # The top hit must mention both query terms.
        assert "python" in hits[0].lower() and "programming" in hits[0].lower(), (
            f"top hit doesn't match both query tokens: {hits[0]!r}"
        )
    finally:
        client.close()


def test_e2_malformed_json_and_unknown_method(tmp_path):
    """Server must not crash on bad input; returns JSON-RPC error codes."""
    db = tmp_path / "memory.db"
    client = _spawn_server(db)
    try:
        client.send("initialize", {"protocolVersion": "2024-11-05"})
        client.send("notifications/initialized", notify=True)

        # Malformed JSON -> parse error
        line = client.send_raw(b'{"this is not valid json\n')
        assert line is not None
        err = json.loads(line)
        assert err.get("error", {}).get("code") == -32700, f"expected parse error, got {err}"

        # Server still alive: ping works
        resp = client.send("ping")
        assert resp.get("result") == {}

        # Unknown method -> method not found
        resp2 = client.send("does_not_exist")
        assert resp2.get("error", {}).get("code") == -32601, resp2
    finally:
        client.close()
