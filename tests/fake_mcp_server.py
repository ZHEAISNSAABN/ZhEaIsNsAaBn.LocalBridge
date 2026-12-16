#!/usr/bin/env python3
"""Fake stdio MCP server fixture: no database, canned rows.

Env FAKE_MCP_ROWS sets row count; rows include a planted secret-looking
value so redaction probes have something to catch.
"""
import json
import os
import sys


def handle(msg):
    method, rid = msg.get("method"), msg.get("id")
    if rid is None:
        return None
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {},
                  "serverInfo": {"name": "fake", "version": "0"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "query", "inputSchema": {"type": "object"}}]}
    elif method == "tools/call":
        sql = msg.get("params", {}).get("arguments", {}).get("sql", "")
        rows = int(os.environ.get("FAKE_MCP_ROWS", "3"))
        lines = ["id\tname\tnote", "1\talpha\tpassword=supersecretvalue123"]
        lines += [f"{i}\trow{i}\tok" for i in range(2, rows + 1)]
        result = {"content": [{"type": "text",
                               "text": "\n".join(lines) + f"\n-- sql: {sql}"}],
                  "isError": False}
    else:
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": -32601, "message": "unknown"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


for line in sys.stdin:
    if line.strip():
        response = handle(json.loads(line))
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()
