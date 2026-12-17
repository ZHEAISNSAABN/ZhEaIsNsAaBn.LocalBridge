#!/usr/bin/env python3
"""Bundled read-only SQL MCP server (stdio), stdlib only.

Stdlib has no SQL Server/PostgreSQL driver, so this server shells to the
vendor CLI with fixed argv when present: sqlcmd for SQL Server, psql for
PostgreSQL. When the CLI is absent the query tool returns an explicit
unavailable error, never a fabricated result.

Configuration is environment only, set by the bridge from bridge config:
  LOCALBRIDGE_DB_KIND      sqlserver | postgres
  LOCALBRIDGE_DB_SERVER    host/instance        (sqlcmd -S / psql -h)
  LOCALBRIDGE_DB_NAME      database             (sqlcmd -d / psql -d)
  LOCALBRIDGE_DB_USER      read-only login      (sqlcmd -U / psql -U)
  LOCALBRIDGE_DB_PORT      postgres port (optional)
  SQLCMDPASSWORD / PGPASSWORD  password, read by the vendor CLI itself

The login MUST be read-only at the database (db_datareader / SELECT
grant). This server additionally refuses non-SELECT input as defence in
depth; the bridge template/free-SELECT guard is the primary gate.
Run: python -m localbridge.sql_mcp_server
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys

MAX_OUTPUT_BYTES = 1048576
QUERY_TIMEOUT_SECONDS = 60


def _argv(sql: str) -> list[str] | None:
    kind = os.environ.get("LOCALBRIDGE_DB_KIND", "sqlserver")
    server = os.environ.get("LOCALBRIDGE_DB_SERVER", "")
    name = os.environ.get("LOCALBRIDGE_DB_NAME", "")
    user = os.environ.get("LOCALBRIDGE_DB_USER", "")
    if kind == "sqlserver":
        exe = shutil.which("sqlcmd")
        if not exe or not server or not name:
            return None
        # Executable first, then flags in order; password stays in
        # SQLCMDPASSWORD (read by sqlcmd itself), never in argv.
        argv = [exe, "-S", server, "-d", name]
        if user:
            argv += ["-U", user]
        else:
            argv.append("-E")  # trusted connection, no password anywhere
        argv += ["-b", "-W", "-s", "\t", "-Q", sql]
        return argv
    if kind == "postgres":
        exe = shutil.which("psql")
        if not exe or not name:
            return None
        # Executable first, then flags in order; password stays in
        # PGPASSWORD (read by psql itself), never in argv.
        argv = [exe]
        if server:
            argv += ["-h", server]
        port = os.environ.get("LOCALBRIDGE_DB_PORT", "")
        if port:
            argv += ["-p", port]
        if user:
            argv += ["-U", user]
        argv += ["-d", name, "-v", "ON_ERROR_STOP=1", "-A", "-F", "\t",
                 "-c", sql]
        return argv
    return None


def run_query(sql) -> tuple[str, bool]:
    if not isinstance(sql, str) or not re.match(r"(?i)^\s*select\b", sql):
        return "refused: only SELECT queries are accepted", True
    if ";" in sql.strip().rstrip(";"):
        return "refused: multiple statements are not accepted", True
    argv = _argv(sql)
    if argv is None:
        kind = os.environ.get("LOCALBRIDGE_DB_KIND", "sqlserver")
        cli = "sqlcmd" if kind == "sqlserver" else "psql"
        return (f"unavailable: {cli} not found or database not configured "
                f"on this machine", True)
    try:
        proc = subprocess.run(argv, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT,
                              timeout=QUERY_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired:
        return f"unavailable: query timed out after {QUERY_TIMEOUT_SECONDS}s", True
    except OSError as exc:
        return f"unavailable: could not start database CLI: {exc}", True
    text = proc.stdout.decode("utf-8", errors="replace")
    if len(text.encode("utf-8", errors="replace")) > MAX_OUTPUT_BYTES:
        text = text.encode("utf-8", errors="replace")[:MAX_OUTPUT_BYTES] \
            .decode("utf-8", errors="replace") + "\n[truncated: server output cap]"
    return text, proc.returncode != 0


TOOLS = [{
    "name": "query",
    "description": "Run one read-only SELECT against the configured database.",
    "inputSchema": {
        "type": "object",
        "properties": {"sql": {"type": "string"}},
        "required": ["sql"],
    },
}]


def handle(msg: dict) -> dict | None:
    method, rid = msg.get("method"), msg.get("id")
    if rid is None:
        return None
    if method == "initialize":
        result = {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "localbridge-sql-readonly", "version": "0.7.0"},
        }
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = msg.get("params", {})
        if params.get("name") != "query":
            text, is_error = f"unknown tool: {params.get('name')}", True
        else:
            text, is_error = run_query(params.get("arguments", {}).get("sql"))
        result = {"content": [{"type": "text", "text": text}],
                  "isError": is_error}
    else:
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": -32601, "message": f"unknown method {method}"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        response = handle(msg)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
