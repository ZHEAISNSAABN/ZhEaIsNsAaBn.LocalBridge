#!/usr/bin/env python3
"""Policy-gated read-only MCP client for the reviewer seat.

Bridge config (on the machine, never in a repo) allowlists MCP servers by
id. Each server is a stdio command spawned with fixed argv, no shell.
Credentials live in that config's env block and are passed only to the
server process; they never enter packs, ledgers, or policy output.

Query modes (Hassan, 2026-12-16):
  - templates default: named, typed-parameter queries built here
  - free SELECT only with explicit per-review approval (approvedBy),
    behind a parser guard; the database login itself must be read-only

Repo-supplied config may only lower: disable servers or tighten caps.
Adding a server, enabling a disabled one, or raising a cap from repo
config is ignored and audited.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import subprocess
import threading
import time

MCP_CEILINGS = {
    "maxRows": 500,
    "maxBytes": 262144,
    "maxSeconds": 120,
    "maxCallsPerReview": 20,
}
MCP_DEFAULTS = {
    "enabled": False,
    "maxRows": 100,
    "maxBytes": 65536,
    "maxSeconds": 30,
    "maxCallsPerReview": 10,
}
SERVER_KINDS = {"sqlserver", "postgres", "external"}
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
BANNED_SQL_RE = re.compile(
    r"(?i)\b(insert|update|delete|merge|drop|alter|create|truncate|exec|"
    r"execute|grant|revoke|backup|restore|shutdown|into|openrowset|"
    r"opendatasource|xp_\w+|sp_\w+|copy|vacuum|call|do)\b")
# A caller-supplied row cap is only trusted as a plain integer literal,
# clamped to max_rows. Expressions, TOP PERCENT / WITH TIES and LIMIT ALL
# can all exceed the cap, so they are refused rather than rewritten.
TOP_START_RE = re.compile(r"(?i)\btop\b(?=\s*(?:\(|\d))")
TOP_LITERAL_RE = re.compile(
    r"(?i)\btop\s*(?:\(\s*\(?\s*(\d+)\s*\)?\s*\)|(\d+)(?![\d.]))"
    r"(\s*percent\b|\s*with\s+ties\b)?")
LIMIT_START_RE = re.compile(r"(?i)\blimit\b")
LIMIT_LITERAL_RE = re.compile(
    r"(?i)\blimit\s+(?:\(\s*\(?\s*(\d+)\s*\)?\s*\)|(\d+))"
    r"(?![\d.])(?!\s*[-+*/%<>=])")


class McpRefused(Exception):
    """Refusal with a caller-safe reason (never a silent pass)."""


def _params_hash(params: dict) -> str:
    canonical = json.dumps(params, sort_keys=True, ensure_ascii=False)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_identifier(value, field: str) -> str:
    if not isinstance(value, str) or not IDENT_RE.match(value):
        raise McpRefused(f"invalid {field} identifier")
    return value


def quote_identifier(kind: str, identifier: str) -> str:
    """Dialect-quote an identifier, doubling the closing quote character.

    Safe construction, not a bound parameter: the MCP query tool carries
    one SQL string (sqlcmd -Q / psql -c), so no parameter channel exists.
    Identifiers are validated first (IDENT_RE); quoting is defense in
    depth so a future validation change cannot reopen interpolation.
    """
    if kind == "sqlserver":
        return "[" + identifier.replace("]", "]]") + "]"
    return '"' + identifier.replace('"', '""') + '"'


def quote_literal(value: str) -> str:
    """Quote a string literal, doubling single quotes (safe construction,
    not a bound parameter; see quote_identifier)."""
    return "'" + value.replace("'", "''") + "'"


def build_template_sql(kind: str, template: str, params: dict,
                       max_rows: int) -> str:
    """Named read-only queries. Identifiers validated, then dialect-quoted;
    string values quote-doubled. Safe construction, not bound parameters:
    the MCP query tool carries one SQL string, no parameter channel."""
    if not isinstance(params, dict):
        raise McpRefused("template params must be an object")
    schema = validate_identifier(params.get("schema", "dbo" if kind == "sqlserver"
                                            else "public"), "schema")
    if template == "tables":
        if kind == "sqlserver":
            return ("SELECT TOP (%d) TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE "
                    "FROM INFORMATION_SCHEMA.TABLES ORDER BY TABLE_SCHEMA, TABLE_NAME"
                    % max_rows)
        return ("SELECT table_schema, table_name, table_type "
                "FROM information_schema.tables ORDER BY 1, 2 LIMIT %d" % max_rows)
    if template == "migration-history":
        if kind == "sqlserver":
            return ("SELECT TOP (%d) MigrationId, ProductVersion "
                    "FROM dbo.__EFMigrationsHistory ORDER BY MigrationId" % max_rows)
        return ('SELECT "MigrationId", "ProductVersion" '
                'FROM "__EFMigrationsHistory" ORDER BY "MigrationId" LIMIT %d'
                % max_rows)
    table = validate_identifier(params.get("table"), "table")
    if template == "columns":
        if kind == "sqlserver":
            return ("SELECT TOP (%d) COLUMN_NAME, DATA_TYPE, IS_NULLABLE, "
                    "CHARACTER_MAXIMUM_LENGTH FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
                    "ORDER BY ORDINAL_POSITION"
                    % (max_rows, quote_literal(schema), quote_literal(table)))
        return ("SELECT column_name, data_type, is_nullable, "
                "character_maximum_length FROM information_schema.columns "
                "WHERE table_schema = %s AND table_name = %s "
                "ORDER BY ordinal_position LIMIT %d"
                % (quote_literal(schema), quote_literal(table), max_rows))
    qualified = "%s.%s" % (quote_identifier(kind, schema),
                           quote_identifier(kind, table))
    if template == "row-count":
        return "SELECT COUNT(*) AS row_count FROM %s" % qualified
    if template == "sample-rows":
        limit = params.get("limit", max_rows)
        if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
            raise McpRefused("limit must be a positive integer")
        limit = min(limit, max_rows)
        if kind == "sqlserver":
            return "SELECT TOP (%d) * FROM %s" % (limit, qualified)
        return "SELECT * FROM %s LIMIT %d" % (qualified, limit)
    raise McpRefused(f"unknown MCP template: {template}")


TEMPLATES = ["tables", "columns", "row-count", "sample-rows", "migration-history"]


def _clamp_top(text: str, max_rows: int) -> str:
    """Clamp every TOP literal to max_rows; refuse non-literal TOP."""
    for start in TOP_START_RE.finditer(text):
        match = TOP_LITERAL_RE.match(text, start.start())
        if match is None or match.group(3):
            raise McpRefused(
                "TOP must be a plain integer literal "
                "(no PERCENT, WITH TIES, or expressions)")
    return TOP_LITERAL_RE.sub(
        lambda m: "TOP (%d)" % min(int(m.group(1) or m.group(2)), max_rows),
        text)


def _clamp_limit(text: str, max_rows: int) -> tuple[str, bool]:
    """Clamp every LIMIT literal; also report a depth-0 (outer) LIMIT.

    An inner LIMIT (subquery) does not cap the outer result, so the caller
    still appends an outer LIMIT when none exists at parenthesis depth 0.
    """
    has_outer = False
    for start in LIMIT_START_RE.finditer(text):
        if LIMIT_LITERAL_RE.match(text, start.start()) is None:
            raise McpRefused("LIMIT must be a plain integer literal")
        prefix = text[:start.start()]
        if prefix.count("(") == prefix.count(")"):
            has_outer = True
    clamped = LIMIT_LITERAL_RE.sub(
        lambda m: "LIMIT %d" % min(int(m.group(1) or m.group(2)), max_rows),
        text)
    return clamped, has_outer


def guard_free_select(kind: str, sql, max_rows: int) -> str:
    """Single read-only SELECT or refusal. Fail closed on anything clever."""
    if not isinstance(sql, str) or not sql.strip():
        raise McpRefused("free SELECT requires sql text")
    text = sql.strip()
    if "--" in text or "/*" in text or "*/" in text or "#" in text:
        raise McpRefused("comments are not allowed in free SELECT")
    if text.endswith(";"):
        text = text[:-1].strip()
    if ";" in text:
        raise McpRefused("multiple statements are not allowed")
    if not re.match(r"(?i)^select\b", text):
        raise McpRefused("free query must start with SELECT")
    banned = BANNED_SQL_RE.search(text)
    if banned:
        raise McpRefused(f"banned keyword in free SELECT: {banned.group(1)}")
    if kind == "sqlserver":
        text = _clamp_top(text, max_rows)
        # An inner (subquery) TOP does not cap the outer result: only a TOP
        # directly after SELECT [DISTINCT|ALL] counts as the outer cap.
        if not re.match(r"(?i)^select\s+(distinct\s+|all\s+)?"
                        r"top\b(?=\s*(?:\(|\d))", text):
            text = re.sub(r"(?i)^select\s+(distinct\s+|all\s+)?",
                          lambda m: "SELECT " + (m.group(1) or "") +
                          "TOP (%d) " % max_rows, text, count=1)
    if kind == "postgres":
        text, has_outer_limit = _clamp_limit(text, max_rows)
        if not has_outer_limit:
            text = text + " LIMIT %d" % max_rows
    return text


class McpConfig:
    """Effective MCP policy from bridge config; repo config only lowers."""

    def __init__(self, config: dict | None):
        self.audit: list[dict] = []
        self.config_error: str | None = None
        self.effective = dict(MCP_DEFAULTS)
        self.servers: dict[str, dict] = {}
        if config is None:
            return
        if not isinstance(config, dict):
            self.config_error = "mcp config must be an object"
            return
        for key, value in config.items():
            if key == "enabled":
                if not isinstance(value, bool):
                    self.config_error = "mcp.enabled must be a boolean"
                else:
                    self.effective["enabled"] = value
            elif key in MCP_CEILINGS:
                if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                    self.config_error = f"mcp.{key} must be a positive integer"
                    continue
                if value > MCP_CEILINGS[key]:
                    self.audit.append({"event": "mcp_cap_clamped", "key": key,
                                       "requested": value,
                                       "ceiling": MCP_CEILINGS[key]})
                    value = MCP_CEILINGS[key]
                # Bridge config is the owner's: it may set up to the ceiling.
                self.effective[key] = value
            elif key == "servers":
                self._load_servers(value)
            else:
                self.config_error = f"unknown mcp config key: {key}"
        if self.config_error:
            self.effective["enabled"] = False
            self.audit.append({"event": "mcp_config_fail_closed",
                               "error": self.config_error})

    def _load_servers(self, value) -> None:
        if not isinstance(value, list):
            self.config_error = "mcp.servers must be a list"
            return
        for entry in value:
            if not isinstance(entry, dict):
                self.config_error = "mcp server entry must be an object"
                return
            sid, kind = entry.get("id"), entry.get("kind")
            command = entry.get("command")
            if not isinstance(sid, str) or not IDENT_RE.match(sid.replace("-", "_")):
                self.config_error = f"invalid mcp server id: {sid!r}"
                return
            if kind not in SERVER_KINDS:
                self.config_error = f"mcp server {sid}: kind must be one of {sorted(SERVER_KINDS)}"
                return
            if not isinstance(command, list) or not command or not all(
                    isinstance(c, str) and c for c in command):
                self.config_error = f"mcp server {sid}: command must be a non-empty argv list"
                return
            env = entry.get("env", {})
            if not isinstance(env, dict) or not all(
                    isinstance(k, str) and isinstance(v, str)
                    for k, v in env.items()):
                self.config_error = f"mcp server {sid}: env must be string map"
                return
            self.servers[sid] = {
                "id": sid, "kind": kind, "command": command, "env": env,
                "enabled": entry.get("enabled", True) is True,
            }

    def lowered_view(self, repo_config: dict | None) -> tuple[dict, set, list]:
        """Apply repo config: disable/narrow only. Returns (caps, disabled, audit)."""
        caps = dict(self.effective)
        disabled: set = set()
        audit: list[dict] = []
        if repo_config is None:
            return caps, disabled, audit
        if not isinstance(repo_config, dict):
            audit.append({"event": "mcp_repo_config_ignored",
                          "reason": "not an object"})
            return caps, disabled, audit
        for key, value in repo_config.items():
            if key in MCP_CEILINGS and isinstance(value, int) \
                    and not isinstance(value, bool) and value > 0:
                if value < caps[key]:
                    caps[key] = value
                elif value > caps[key]:
                    audit.append({"event": "mcp_repo_escalation_ignored",
                                  "key": key, "requested": value})
            elif key == "disabledServers" and isinstance(value, list):
                disabled.update(v for v in value if isinstance(v, str))
            elif key == "servers":
                audit.append({"event": "mcp_repo_escalation_ignored",
                              "key": "servers",
                              "reason": "repo config cannot add MCP servers"})
            elif key == "enabled" and value is False:
                caps["enabled"] = False
            else:
                audit.append({"event": "mcp_repo_escalation_ignored", "key": key})
        return caps, disabled, audit

    def public(self) -> dict:
        # Never expose command argv or env (credentials) in policy output.
        return {
            "enabled": self.effective["enabled"],
            "caps": {k: self.effective[k] for k in MCP_CEILINGS},
            "ceilings": MCP_CEILINGS,
            "servers": [{"id": s["id"], "kind": s["kind"],
                         "enabled": s["enabled"]}
                        for s in self.servers.values()],
            "templates": TEMPLATES,
            "configError": self.config_error,
            "audit": self.audit,
        }


class StdioMcpClient:
    """Minimal MCP client: newline JSON-RPC over a spawned stdio server."""

    def __init__(self, server: dict, timeout: int):
        self.server = server
        self.timeout = timeout
        self.proc = None
        self._queue: queue.Queue = queue.Queue()
        self._next_id = 0

    def __enter__(self):
        env = dict(os.environ)
        env.update(self.server.get("env", {}))
        self.proc = subprocess.Popen(
            self.server["command"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
        threading.Thread(target=self._reader, daemon=True).start()
        self._request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "localbridge-reviewer", "version": "0.7.0"},
        })
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self

    def __exit__(self, *exc):
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            for stream in (self.proc.stdin, self.proc.stdout):
                try:
                    stream.close()
                except Exception:
                    pass
        return False

    def _reader(self):
        try:
            for line in self.proc.stdout:
                self._queue.put(line)
        except Exception:
            pass
        self._queue.put(None)

    def _send(self, payload: dict) -> None:
        self.proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def _request(self, method: str, params: dict) -> dict:
        self._next_id += 1
        rid = self._next_id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method,
                    "params": params})
        deadline = time.time() + self.timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise McpRefused(f"MCP server timed out after {self.timeout}s (cap)")
            try:
                line = self._queue.get(timeout=remaining)
            except queue.Empty:
                raise McpRefused(f"MCP server timed out after {self.timeout}s (cap)")
            if line is None:
                raise McpRefused("MCP server exited unexpectedly")
            try:
                msg = json.loads(line.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if msg.get("id") != rid:
                continue
            if "error" in msg:
                raise McpRefused(f"MCP error: {msg['error'].get('message', 'unknown')}")
            return msg.get("result", {})

    def list_tools(self) -> list:
        return self._request("tools/list", {}).get("tools", [])

    def call_tool(self, name: str, arguments: dict) -> dict:
        return self._request("tools/call", {"name": name, "arguments": arguments})


def extract_text(result: dict) -> tuple[str, bool]:
    parts, is_error = [], bool(result.get("isError"))
    for item in result.get("content", []) or []:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text", "")))
    return "\n".join(parts), is_error
