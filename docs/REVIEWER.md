# Reviewer seat

The reviewer seat is the first HarmlessHarness seat, built into LocalBridge.
It verifies work in an allowlisted root and returns a structured verdict
backed by a sealed evidence pack. It cannot write, commit, push, or run a
shell: callers pick a fixed verification template by name, never a command.

## Endpoints

- `GET /review/tools` — the complete tool registry (read/verify/compute only)
- `GET /review/policy` — effective policy, ceilings, config audit entries
- `GET /review/ledger?limit=50` — recent append-only ledger entries
- `POST /review/verify` — `{"root": "<id>", "checks": ["dotnet-build", "dotnet-test", "zh-check"]}`
- `POST /review/pack` — `{"root": "<id>", "rev": "HEAD"}` or `{"root": "<id>", "scope": "both"}`
- `POST /review/run` — verify + pack + verdict + ledger in one call:
  `{"root": "<id>", "checks": [...], "rev": "HEAD", "loopCount": 0, "oracleVersion": "oracle/1.0", "hassanMinutes": 0}`

Check templates: `dotnet-build`, `dotnet-test` (auto-detected
`.slnx`/`.sln`/`.csproj` in the root), `zh-check`, `zh-doctor`,
`python-tests`. A missing tool or target is an explicit `no-verdict`,
never a pass.

## Verdict schema (version 1.0)

```json
{
  "verdictSchemaVersion": "1.0",
  "correlationId": "rev-…",
  "verdict": "pass | fail | no-verdict",
  "advisory": true,
  "reasons": ["why there is no verdict, when applicable"],
  "findings": [{"check": "dotnet-test", "kind": "check_failed", "exitCode": 1, "counts": {}}],
  "loopCount": 0,
  "oracleVersion": "oracle/1.0",
  "gateVersions": {"zh": "2.4.0"},
  "packHash": "sha256:…",
  "rootId": "…", "head": "…",
  "startedAt": "…", "finishedAt": "…"
}
```

Rules: any failed check → `fail`. Any check that could not run, timed out,
hit a cap, or a truncated evidence pack → `no-verdict` with reasons. `pass`
requires every requested check to pass on a complete pack. Verdicts are
advisory in v1; nothing is blocked automatically.

## Evidence pack (schema 1.0)

Changed-file list, patch (secret-denied files excluded, secret-looking
content redacted/excluded), verify results, oracle version, head commit,
explicit truncation markers, and a `sha256:` seal over the canonical pack.
One correlation ID ties trigger → pack → verify → verdict → ledger.

## Oracle versioning

The oracle is the acceptance criteria a verdict was judged against: which
checks ran, which gate versions, loop-count definition (test/gate failure
cycles until polished), and spot-check sampling. It is versioned
(`oracle/1.0`, `oracle/1.1`, …), frozen per experiment, and recorded in
every verdict and ledger entry. Changing criteria means a new oracle
version; results across oracle versions are not silently comparable.

## Ledger (schema 1.0)

Append-only JSONL (`review-ledger.jsonl` by default, gitignored). Each entry
records correlation ID, timestamps, root/head, verdict, oracle and gate
versions, loop count, pack hash, per-check status/counts/duration, and cost
in three currencies — subscription-limit units, API cash, and Hassan
minutes. Unknown/opaque cost is recorded as `"unknown"`, never zero.

## Policy: config only lowers

The optional `reviewer` section in `bridge.json` can tighten caps
(`maxOutputBytes`, `maxCheckSeconds`, `maxTotalSeconds`, `maxPackBytes`),
disable checks, or disable the reviewer. It can never raise a cap above the
built-in ceiling or enable write/shell access; escalation attempts are
clamped/ignored and written to the policy audit. Unknown keys or malformed
values fail closed: the reviewer is disabled and verdicts say why.

## MCP read evidence

Policy-gated read-only database evidence via stdio MCP servers
(SQL Server first, PostgreSQL same shape): templates by default, free
SELECT only with explicit per-review approval. See [MCP.md](MCP.md).

## Safety

Allowlisted roots only; secret-pattern files denied; outputs redacted and
capped; fixed argv templates with no shell; audit lines without file
contents; kill switch (`--disabled` / `LOCALBRIDGE_ENABLED=0`) refuses
every endpoint except `/health`. Bind to the tailnet address and allowlist
source IPs exactly as before.
