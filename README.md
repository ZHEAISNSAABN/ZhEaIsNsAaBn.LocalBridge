# LocalBridge — git read bridge + reviewer seat

LocalBridge exposes local project repos to an agent over a private network
(Tailscale) with a deliberately small surface: fixed git read commands and
fixed verification templates. No shell, no caller-supplied argv, no writes
to any repo.

The reviewer seat (first HarmlessHarness seat) adds verified build/test/gate
results, a sealed evidence pack, a structured verdict
(pass / fail / explicit no-verdict), and an append-only cost ledger.
See [docs/REVIEWER.md](docs/REVIEWER.md).

## Layout

- `src/localbridge/git_lite.py` — HTTP bridge: git read endpoints + routing
- `src/localbridge/reviewer.py` — reviewer seat: verify templates, evidence
  pack, verdict, ledger, only-lowers policy
- `localbridge_git_lite.py` — root entry-point shim (existing run commands
  keep working)
- `tools/make_bridge_config.py` — generate `bridge.json` from parent folders
- `config/bridge.example.json` — example configuration
- `tests/` — unittest suite (patch mode + reviewer probes)
- `docs/` — setup and reviewer-seat documentation

## Run

```
python tools/make_bridge_config.py D:\Workspaces\ACIGNewWorld\GeneralClaimsProjs
python localbridge_git_lite.py --config bridge.json --bind 100.99.1.105 --port 8765 --allow 100.83.113.99
```

One root per project folder (the folder containing `.git`); the bridge never
descends on its own. See [docs/SETUP.md](docs/SETUP.md).

## Git read endpoints

- `GET /health` — version + root ids
- `GET /repos` — per-root exists/isGit/branch/head
- `GET /git/status?root=<id>`
- `GET /git/log?root=<id>&n=5&rev=HEAD`
- `GET /git/show?root=<id>&rev=HEAD&mode=stat|name|patch[&path=<rel>]`
- `GET /git/diff?root=<id>&mode=stat|name|patch|full&scope=worktree|staged|both[&path=<rel>]`
- `GET /git/ls-files?root=<id>`
- `POST /git/check-ignore?root=<id>` body `{"paths": [...]}`
- `GET /git/file?root=<id>&path=<rel>`

## Reviewer endpoints

- `GET /review/tools`, `GET /review/policy`, `GET /review/ledger?limit=50`
- `POST /review/verify` — `{"root": "<id>", "checks": ["dotnet-build", "dotnet-test", "zh-check"]}`
- `POST /review/pack` — sealed evidence pack for a rev or the working tree
- `POST /review/run` — verify + pack + verdict + ledger entry

## Safety

Tailnet bind only, source-IP allowlist, kill switch (`--disabled` /
`LOCALBRIDGE_ENABLED=0`), secret path/content denials and redaction, output
caps with explicit truncation flags, audit lines without file contents.
Bridge config can only lower reviewer permissions, never raise them.
Read/verify only: no endpoint writes to any repo.
