# MCP read evidence (reviewer seat)

The reviewer seat can gather live database evidence through policy-gated,
read-only MCP servers running on the same machine (stdio transport only).
SQL Server first; PostgreSQL uses the same slot shape.

## Honest implementation choice

Python stdlib has no SQL Server/PostgreSQL driver. The bridge therefore
ships a minimal bundled stdio MCP server
(`python -m localbridge.sql_mcp_server`) that shells to the vendor CLI
with fixed argv — `sqlcmd` for SQL Server, `psql` for PostgreSQL — when
present. When the CLI or database config is absent, the query tool
returns an explicit `unavailable` error; nothing is fabricated. Any
external MCP server exposing a `query` tool can be allowlisted instead.

## Configuration (bridge.json, on the machine only)

```json
"mcp": {
  "enabled": true,
  "maxRows": 100, "maxBytes": 65536, "maxSeconds": 30,
  "maxCallsPerReview": 10,
  "servers": [{
    "id": "sql-dev", "kind": "sqlserver", "enabled": true,
    "command": ["python", "-m", "localbridge.sql_mcp_server"],
    "env": {
      "LOCALBRIDGE_DB_KIND": "sqlserver",
      "LOCALBRIDGE_DB_SERVER": "localhost",
      "LOCALBRIDGE_DB_NAME": "GeneralClaimsDev",
      "LOCALBRIDGE_DB_USER": "bridge_reader",
      "SQLCMDPASSWORD": "<read-only login password>"
    }
  }]
}
```

Credentials live only here and in the server process environment. They
never appear in policy output, packs, or the ledger. The database login
**must be read-only at the database** (`db_datareader` / `SELECT` grant);
bridge guards are defence in depth, not the enforcement boundary.
Omit `LOCALBRIDGE_DB_USER` for a trusted Windows connection (`sqlcmd -E`).
PostgreSQL: `kind: "postgres"`, `LOCALBRIDGE_DB_KIND: "postgres"`,
`PGPASSWORD`, optional `LOCALBRIDGE_DB_PORT`.

## Query modes

- **Templates (default):** `tables`, `columns`, `row-count`,
  `sample-rows` (full data, capped), `migration-history`. Typed params;
  identifiers validated, never interpolated raw.
- **Free SELECT:** only with explicit per-review approval —
  `"approvedBy": "Hassan"` in the request. Parser guard: single
  statement, must start with `SELECT`, no comments, write/DDL keywords
  rejected, `TOP (cap)` / `LIMIT cap` injected when absent.

## Endpoints

- `POST /review/mcp` — one query:
  `{"server": "sql-dev", "template": "sample-rows", "params": {"table": "Claims"}}`
  or `{"server": "sql-dev", "sql": "SELECT ...", "approvedBy": "Hassan"}`
- `POST /review/run` accepts `mcpRequests: [...]` and
  `repoMcpConfig: {...}`; evidence lands in the sealed pack as
  `mcpEvidence` (labelled untrusted, source + params hash), call count
  and hashes in the ledger. Requested-but-unavailable or truncated MCP
  evidence makes the verdict `no-verdict` with reasons — never a silent
  pass.
- `GET /review/policy` includes MCP state (server ids/kinds/caps only —
  never command argv or env).

## Guardrails

Allowlisted servers only; repo config can only lower (disable servers,
tighten caps) — adding a server or raising a cap from repo config is
ignored and audited. Row/byte/time caps with explicit truncation
markers; results secret-redacted; every call audited with the review
correlation ID; kill switch refuses MCP with everything else; server
failure is an explicit `unavailable`/`refused`/`error` status.

## Unproven until run on a real machine

Real `sqlcmd`/`psql` execution, output shape against a live database,
and read-only login setup. Tests use a fake stdio MCP server fixture.
