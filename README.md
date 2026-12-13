# LocalBridge git-lite v0.5.0 — multi-root

One root per project folder. A parent folder holding several projects
gets one root entry per project (each path points at the folder that
contains `.git`); the bridge never descends on its own.

## Run

Generate bridge.json from a parent folder (finds every project with .git,
backs up any existing config):

```
python make_bridge_config.py D:\Workspaces\ACIGNewWorld\GeneralClaimsProjs
```

Then start the bridge:

```
python localbridge_git_lite.py --config bridge.json --bind 100.99.1.105 --port 8765 --allow 100.83.113.99
```

See SETUP.md for the one-paste home-PC setup.

Or without a config file:

```
python localbridge_git_lite.py --root generalclaims=D:\Workspaces\ACIGNewWorld\GeneralClaimsProjs\GeneralClaimsOnlineServices --root other=D:\path\to\OtherRepo --bind 100.99.1.105 --port 8765 --allow 100.83.113.99
```

Add every project folder under your parent folder as its own root entry
in bridge.json, restart the service, and `GET /health` lists them all.

## Endpoints

- `GET /health` — version + root ids
- `GET /repos` — per-root exists/isGit/branch/head
- `GET /git/status?root=<id>`
- `GET /git/log?root=<id>&n=5&rev=HEAD`
- `GET /git/show?root=<id>&rev=HEAD&mode=stat|name|patch[&path=<rel>]` — patch returns the commit's unified diff line-by-line; optional `path` filters to one file or folder
- `GET /git/diff?root=<id>&mode=stat|name|patch|full&scope=worktree|staged|both[&path=<rel>]` — `patch` (alias `full`) returns the working-tree/staged unified diff

Patch safety (both endpoints): secret-denied paths (including rename sources)
are excluded and listed in `excludedSecretFiles`; each remaining file's patch
is scanned and secret-looking content is excluded into `deniedContentFiles`;
output is capped at 64 KB with an explicit `truncated` flag. Revs are
validated and resolved to a commit before use; path filters must be plain
repo-relative paths (no `..`, no pathspec magic, secret paths refused).
- `GET /git/ls-files?root=<id>` — tracked files with mode + size
- `POST /git/check-ignore?root=<id>` body `{"paths": [...]}` — subset matched by any .gitignore (root + nested)
- `GET /git/file?root=<id>&path=<rel>` — read one text file (secret-denied paths and secret-looking content refused, 256 KB cap, no path escape)

Safety unchanged from v0.4.0: tailnet bind only, source-IP allowlist,
kill switch (`--disabled` / `LOCALBRIDGE_ENABLED=0`), secret path/content
denials, output caps, audit lines without file contents. Read-only: no
endpoint writes to any repo.
