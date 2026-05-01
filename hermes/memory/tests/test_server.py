"""Tests for the MCP stdio server (hand-rolled JSON-RPC)."""
from __future__ import annotations

import io
import json
import time
from pathlib import Path
from typing import List

import pytest

from hermes.memory.server import (
    TOOL_SCHEMAS,
    ToolDispatcher,
    handle_message,
    serve,
)
from hermes.memory.store import MemoryStore


def _drain(out: io.StringIO) -> List[dict]:
    out.seek(0)
    return [json.loads(line) for line in out.read().splitlines() if line.strip()]


def test_initialize(db_path: Path) -> None:
    s = MemoryStore(db_path)
    inp = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}) + "\n"
    )
    out = io.StringIO()
    serve(stdin=inp, stdout=out, store=s)
    msgs = _drain(out)
    assert len(msgs) == 1
    r = msgs[0]["result"]
    assert r["serverInfo"]["name"] == "hermes-memory"
    assert "tools" in r["capabilities"]


def test_tools_list(db_path: Path) -> None:
    s = MemoryStore(db_path)
    inp = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n"
    )
    out = io.StringIO()
    serve(stdin=inp, stdout=out, store=s)
    msg = _drain(out)[0]
    names = {t["name"] for t in msg["result"]["tools"]}
    assert names == {"memory_search", "memory_append", "memory_recent", "memory_stats"}


def test_tools_call_append_then_search(db_path: Path) -> None:
    s = MemoryStore(db_path)
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "memory_append",
                    "arguments": {"kind": "fact", "content": "Python is snake"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "memory_search", "arguments": {"query": "Python"}}},
    ]
    inp = io.StringIO("\n".join(json.dumps(m) for m in lines) + "\n")
    out = io.StringIO()
    serve(stdin=inp, stdout=out, store=s)
    msgs = _drain(out)
    assert len(msgs) == 2
    # append result
    ap = json.loads(msgs[0]["result"]["content"][0]["text"])
    assert ap["success"] and "id" in ap
    # search result
    sr = json.loads(msgs[1]["result"]["content"][0]["text"])
    assert sr["success"]
    assert sr["count"] >= 1
    assert any("Python" in r["content"] for r in sr["rows"])


def test_tools_call_unknown(db_path: Path) -> None:
    s = MemoryStore(db_path)
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "memory_nuke", "arguments": {}}}
    inp = io.StringIO(json.dumps(req) + "\n")
    out = io.StringIO()
    serve(stdin=inp, stdout=out, store=s)
    msg = _drain(out)[0]
    envelope = msg["result"]
    assert envelope["isError"] is True
    body = json.loads(envelope["content"][0]["text"])
    assert body["success"] is False
    assert "unknown tool" in body["error"]


def test_tools_call_bad_kind_returns_error_not_exception(db_path: Path) -> None:
    s = MemoryStore(db_path)
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "memory_append",
                      "arguments": {"kind": "INVALID", "content": "x"}}}
    inp = io.StringIO(json.dumps(req) + "\n")
    out = io.StringIO()
    serve(stdin=inp, stdout=out, store=s)
    msg = _drain(out)[0]
    envelope = msg["result"]
    assert envelope["isError"] is True


def test_notifications_are_not_answered(db_path: Path) -> None:
    s = MemoryStore(db_path)
    msgs_in = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},  # no id
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    inp = io.StringIO("\n".join(json.dumps(m) for m in msgs_in) + "\n")
    out = io.StringIO()
    serve(stdin=inp, stdout=out, store=s)
    out_msgs = _drain(out)
    # exactly two responses: for id=1 and id=2
    assert [m["id"] for m in out_msgs] == [1, 2]


def test_parse_error_returns_rpc_error(db_path: Path) -> None:
    s = MemoryStore(db_path)
    inp = io.StringIO("{ not json\n")
    out = io.StringIO()
    serve(stdin=inp, stdout=out, store=s)
    msgs = _drain(out)
    assert msgs[0]["error"]["code"] == -32700


def test_method_not_found(db_path: Path) -> None:
    s = MemoryStore(db_path)
    req = {"jsonrpc": "2.0", "id": 99, "method": "weird/method"}
    inp = io.StringIO(json.dumps(req) + "\n")
    out = io.StringIO()
    serve(stdin=inp, stdout=out, store=s)
    msgs = _drain(out)
    assert msgs[0]["error"]["code"] == -32601


def test_tool_schemas_are_valid(db_path: Path) -> None:
    # Each schema has required fields; inputSchema is a valid JSON schema object
    for t in TOOL_SCHEMAS:
        assert {"name", "description", "inputSchema"} <= t.keys()
        sch = t["inputSchema"]
        assert sch["type"] == "object"
        assert "properties" in sch
