#!/usr/bin/env python3
"""LocalBridge M1-lite: read-only git status/diff over HTTP.

Temporary spike for ZhEaIsNsAaBn.LocalBridge M1. It exposes fixed git
commands only: no shell, no caller-supplied paths, no writes.

Endpoints (multi-root: ?root=<id> selects the configured project):
  GET /health
  GET /repos
  GET /git/status?root=generalclaims
  GET /git/diff?root=generalclaims&mode=stat|name|patch|full&scope=worktree|staged|both[&path=<rel>]
  GET /git/log?root=generalclaims&n=5&rev=HEAD
  GET /git/show?root=generalclaims&rev=HEAD&mode=stat|name|patch[&path=<rel>]
  GET /git/ls-files?root=generalclaims
  POST /git/check-ignore?root=generalclaims  {"paths": ["a/b", ...]}
  GET /git/file?root=generalclaims&path=.gitignore

Roots come from --config bridge.json (roots: [{id, path}, ...]) or
repeated --root id=path. A root whose path is a parent folder gets one
entry per project folder inside it; the bridge never descends on its own.

Safety:
  - binds only to the address passed with --bind (Hassan: tailnet IP)
  - accepts only source IPs passed with --allow (Muse tailnet IP)
  - secret-denied paths are never included in full diffs
  - full patches are scanned per file; secret-looking files are excluded
  - output is capped; audit lines go to stdout without file contents
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VERSION = "0.7.0"
LOG_MAX_N = 20
LOG_BODY_MAX_CHARS = 2000
REV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}$")
SECRET_PATTERNS = [
    ".env*",
    "*.key",
    "*.pem",
    "*.pfx",
    "*secret*",
    "appsettings*.json",
    "id_rsa*",
    "*.user",
    "*.suo",
]
SECRET_CONTENT_RE = re.compile(
    r"(?i)(password\s*=|api[_-]?key\s*=|client[_-]?secret\s*=|bearer\s+[A-Za-z0-9._\-]{12,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
STATUS_MAX_FILES = 500
DIFF_MAX_BYTES = 65536
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
GIT_TIMEOUT_SECONDS = 20
MAX_REQUEST_BODY_BYTES = 1048576


class BridgeError(Exception):
    def __init__(self, status: int, reason: str, message: str):
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.message = message


def parse_content_length(value: str | None) -> int:
    """Validate Content-Length before any body read.

    A negative length must never reach rfile.read(): read(-1) reads until
    EOF, unbounded, bypassing the 1 MB cap. Malformed values are a typed
    400, oversize a 413; neither reads a single body byte.
    """
    if value is None or not value.strip():
        return 0
    try:
        length = int(value)
    except ValueError:
        raise BridgeError(400, "bad_content_length",
                          "Content-Length must be an integer") from None
    if length < 0:
        raise BridgeError(400, "bad_content_length",
                          "Content-Length must not be negative")
    if length > MAX_REQUEST_BODY_BYTES:
        raise BridgeError(413, "too_large", "request body exceeds 1 MB")
    return length


class GitBridge:
    def __init__(self, roots: dict[str, Path], allowed_sources: set[str], enabled: bool,
                 reviewer=None):
        self.roots = roots
        self.allowed_sources = allowed_sources
        self.enabled = enabled
        self.reviewer = reviewer

    def require_reviewer(self):
        if self.reviewer is None:
            raise BridgeError(503, "reviewer_unavailable",
                              "reviewer seat is not configured on this bridge")
        return self.reviewer

    def run_git(self, root: Path, args: list[str], timeout: int = GIT_TIMEOUT_SECONDS,
                stdin_text: str | None = None) -> str:
        cmd = ["git", "-C", str(root), "-c", "color.ui=false", "-c", "core.quotepath=false", *args]
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GIT_PAGER"] = "cat"
        try:
            proc = subprocess.run(
                cmd,
                input=stdin_text.encode("utf-8") if stdin_text is not None else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                env=env,
                check=False,
            )
        except FileNotFoundError as exc:
            raise BridgeError(500, "git_not_found", "git executable was not found on PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise BridgeError(504, "git_timeout", f"git command timed out after {timeout}s") from exc
        out = proc.stdout.decode("utf-8", errors="replace")
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            raise BridgeError(500, "git_failed", err or f"git exited with {proc.returncode}")
        return out

    def require_root(self, root_id: str | None) -> tuple[str, Path]:
        if root_id in (None, ""):
            if len(self.roots) == 1:
                root_id = next(iter(self.roots))
            else:
                raise BridgeError(400, "root_required",
                                  f"root is required; configured roots: {sorted(self.roots)}")
        root = self.roots.get(root_id)
        if root is None:
            raise BridgeError(404, "unknown_root", f"unknown root: {root_id}")
        if not root.exists():
            raise BridgeError(500, "root_missing", f"configured root does not exist: {root_id}")
        inside = self.run_git(root, ["rev-parse", "--is-inside-work-tree"], timeout=10).strip()
        if inside != "true":
            raise BridgeError(500, "root_not_git",
                              f"configured root is not a git work tree: {root_id} "
                              "(point the root at the folder containing .git, not its parent)")
        return root_id, root

    def health(self) -> dict:
        return {
            "ok": True,
            "service": "localbridge-git-lite",
            "version": VERSION,
            "enabled": self.enabled,
            "roots": sorted(self.roots),
        }

    def repos(self) -> dict:
        items = []
        for root_id in sorted(self.roots):
            root = self.roots[root_id]
            item = {"id": root_id, "exists": root.exists(), "isGit": False}
            if root.exists():
                try:
                    inside = self.run_git(root, ["rev-parse", "--is-inside-work-tree"],
                                          timeout=10).strip()
                    item["isGit"] = inside == "true"
                    if item["isGit"]:
                        item["branch"] = self.run_git(
                            root, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=10).strip()
                        item["head"] = self.run_git(root, ["rev-parse", "HEAD"],
                                                    timeout=10).strip()
                except BridgeError as exc:
                    item["error"] = exc.message
            items.append(item)
        return {"repos": items}

    def ls_files(self, root_id: str | None) -> dict:
        root_id, root = self.require_root(root_id)
        raw = self.run_git(root, ["ls-files", "-s", "-z"])
        files = []
        for entry in raw.split("\0"):
            if not entry.strip():
                continue
            meta, _, path = entry.partition("\t")
            parts = meta.split()
            mode = parts[0] if parts else ""
            size = None
            full = root / path
            try:
                size = full.stat().st_size
            except OSError:
                size = None
            files.append({"path": path, "mode": mode, "size": size,
                          "denied": is_secret_path(path)})
            if len(files) >= 20000:
                break
        return {"rootId": root_id, "count": len(files), "files": files}

    def check_ignore(self, root_id: str | None, paths: list) -> dict:
        root_id, root = self.require_root(root_id)
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            raise BridgeError(400, "bad_paths", "paths must be a list of strings")
        if len(paths) > 20000:
            raise BridgeError(400, "bad_paths", "paths capped at 20000")
        stdin_text = "\0".join(paths) + ("\0" if paths else "")
        try:
            raw = self.run_git(root, ["check-ignore", "--no-index", "-z", "--stdin"],
                               stdin_text=stdin_text)
            ignored = [p for p in raw.split("\0") if p]
        except BridgeError as exc:
            # check-ignore exits 1 when nothing matches; that is not a failure.
            if "git exited with 1" in exc.message or exc.message == "":
                ignored = []
            else:
                raise
        return {"rootId": root_id, "ignored": ignored}

    def read_file(self, root_id: str | None, rel: str | None) -> dict:
        root_id, root = self.require_root(root_id)
        if not rel:
            raise BridgeError(400, "bad_path", "path is required")
        if is_secret_path(rel):
            raise BridgeError(403, "denied_path", "path is secret-denied")
        target = (root / rel).resolve()
        if root.resolve() not in target.parents and target != root.resolve():
            raise BridgeError(400, "bad_path", "path escapes the root")
        if not target.is_file():
            raise BridgeError(404, "not_found", "file not found")
        data = target.read_bytes()
        if len(data) > 262144:
            raise BridgeError(413, "too_large", "file exceeds 256 KB read cap")
        if b"\0" in data[:8000]:
            raise BridgeError(415, "binary", "binary files are not served")
        text = data.decode("utf-8", errors="replace")
        if SECRET_CONTENT_RE.search(text):
            raise BridgeError(403, "denied_content", "file content matches a secret pattern")
        return {"rootId": root_id, "path": rel, "bytes": len(data), "text": text}

    def status(self, root_id: str | None) -> dict:
        root_id, root = self.require_root(root_id)
        branch = self.run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=10).strip()
        head = self.run_git(root, ["rev-parse", "HEAD"], timeout=10).strip()
        raw = self.run_git(root, ["status", "--porcelain=v1", "--branch", "--untracked-files=normal"])
        ahead = behind = 0
        upstream = None
        entries: list[dict] = []
        truncated = False
        for line in raw.splitlines():
            if line.startswith("## "):
                upstream, ahead, behind = parse_branch_line(line)
                continue
            if len(entries) >= STATUS_MAX_FILES:
                truncated = True
                continue
            if len(line) < 4:
                continue
            xy = line[:2]
            path = line[3:]
            entries.append(
                {
                    "xy": xy,
                    "path": path,
                    "state": state_name(xy),
                    "denied": is_secret_path(path),
                }
            )
        return {
            "rootId": root_id,
            "branch": branch,
            "head": head,
            "upstream": upstream,
            "ahead": ahead,
            "behind": behind,
            "dirtyCount": len(entries),
            "truncated": truncated,
            "files": entries,
        }

    def resolve_commit(self, root: Path, rev: str) -> str:
        if not REV_RE.match(rev) or ".." in rev or rev.startswith("-"):
            raise BridgeError(400, "bad_rev", "rev must be a plain ref or hash")
        try:
            return self.run_git(
                root, ["rev-parse", "--verify", "--quiet", "--end-of-options",
                       f"{rev}^{{commit}}"], timeout=10
            ).strip()
        except BridgeError:
            raise BridgeError(400, "bad_rev", f"rev does not resolve to a commit: {rev}")

    def log(self, root_id: str | None, n_raw: str | None, rev_raw: str | None) -> dict:
        root_id, root = self.require_root(root_id)
        try:
            n = int(n_raw) if n_raw not in (None, "") else 5
        except ValueError:
            raise BridgeError(400, "bad_n", "n must be an integer")
        if n < 1 or n > LOG_MAX_N:
            raise BridgeError(400, "bad_n", f"n must be between 1 and {LOG_MAX_N}")
        rev = rev_raw or "HEAD"
        commit = self.resolve_commit(root, rev)
        fmt = "%H%x1f%an%x1f%ae%x1f%aI%x1f%cn%x1f%ce%x1f%cI%x1f%s%x1f%b%x1e"
        raw = self.run_git(
            root, ["log", f"-n{n}", "--no-color", f"--format={fmt}", commit, "--", "."]
        )
        commits: list[dict] = []
        for record in raw.split("\x1e"):
            record = record.strip("\n")
            if not record.strip():
                continue
            parts = record.split("\x1f")
            while len(parts) < 9:
                parts.append("")
            body = parts[8].strip()
            commits.append(
                {
                    "hash": parts[0].strip(),
                    "authorName": parts[1],
                    "authorEmail": parts[2],
                    "authorDate": parts[3],
                    "committerName": parts[4],
                    "committerEmail": parts[5],
                    "committerDate": parts[6],
                    "subject": parts[7],
                    "body": body[:LOG_BODY_MAX_CHARS],
                    "bodyTruncated": len(body) > LOG_BODY_MAX_CHARS,
                }
            )
        return {"rootId": root_id, "rev": rev, "count": len(commits), "commits": commits}

    def show(self, root_id: str | None, rev_raw: str | None, mode: str,
             path_filter: str | None = None) -> dict:
        root_id, root = self.require_root(root_id)
        if mode not in {"stat", "name", "patch"}:
            raise BridgeError(400, "bad_mode", "mode must be stat, name, or patch")
        rev = rev_raw or "HEAD"
        commit = self.resolve_commit(root, rev)
        parents = self.run_git(
            root, ["rev-list", "--parents", "-n", "1", commit], timeout=10
        ).split()
        parent = parents[1] if len(parents) > 1 else None
        range_args = [f"{parent}..{commit}"] if parent else [EMPTY_TREE, commit]
        wanted = validate_path_filter(path_filter)
        name_raw = self.run_git(
            root, ["diff", "--name-status", "--no-color", *range_args, "--", "."]
        )
        files: list[dict] = []
        for line in name_raw.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            path = parts[-1]
            if wanted and not path_matches(path, wanted) and not (
                    len(parts) >= 3 and path_matches(parts[1], wanted)):
                continue
            denied = is_secret_path(path) or (len(parts) >= 3 and is_secret_path(parts[1]))
            item = {"status": parts[0], "path": path, "denied": denied}
            if len(parts) >= 3:
                item["fromPath"] = parts[1]
            files.append(item)
            if len(files) >= STATUS_MAX_FILES:
                break
        result: dict = {
            "rootId": root_id,
            "rev": rev,
            "commit": commit,
            "parent": parent,
            "mode": mode,
            "path": wanted,
            "files": files,
            "fileCount": len(files),
            "excludedSecretFiles": [f["path"] for f in files if f["denied"]],
            "truncated": False,
        }
        if mode == "stat":
            stat_args = ["diff", "--stat=120", "--summary", "--no-color",
                         *range_args, "--"]
            stat_args.append(f":(literal){wanted}" if wanted else ".")
            result["stat"] = self.run_git(root, stat_args)
        elif mode == "patch":
            allowed = [f["path"] for f in files if not f["denied"]]
            patch, denied_content, truncated = self.collect_patch(
                allowed,
                lambda path: self.run_git(
                    root, ["diff", "--no-color", "--unified=3", *range_args,
                           "--", f":(literal){path}"]),
            )
            result["patch"] = patch
            result["patchBytes"] = len(patch.encode("utf-8", errors="replace"))
            result["deniedContentFiles"] = denied_content
            result["truncated"] = truncated
        return result

    def collect_patch(self, paths: list[str], fetch) -> tuple[str, list[str], bool]:
        """Per-file patch assembly: secret-content files excluded, cap + flag."""
        patches: list[str] = []
        denied_content: list[str] = []
        total = 0
        truncated = len(paths) > 200
        for path in paths[:200]:
            patch = fetch(path)
            if SECRET_CONTENT_RE.search(patch):
                denied_content.append(path)
                continue
            encoded = patch.encode("utf-8", errors="replace")
            if total + len(encoded) > DIFF_MAX_BYTES:
                remaining = max(0, DIFF_MAX_BYTES - total)
                if remaining:
                    patches.append(encoded[:remaining].decode("utf-8", errors="replace"))
                truncated = True
                break
            patches.append(patch)
            total += len(encoded)
        return "".join(patches), denied_content, truncated

    def diff(self, root_id: str | None, mode: str, scope: str,
             path_filter: str | None = None) -> dict:
        root_id, root = self.require_root(root_id)
        if mode not in {"stat", "name", "patch", "full"}:
            raise BridgeError(400, "bad_mode", "mode must be stat, name, patch, or full")
        wanted = validate_path_filter(path_filter)
        if scope not in {"worktree", "staged", "both"}:
            raise BridgeError(400, "bad_scope", "scope must be worktree, staged, or both")
        scopes = ["worktree", "staged"] if scope == "both" else [scope]
        result: dict = {"rootId": root_id, "mode": mode, "scope": scope,
                        "path": wanted, "sections": {}}
        for one_scope in scopes:
            result["sections"][one_scope] = self.diff_section(root, one_scope, mode, wanted)
        return result

    def diff_section(self, root: Path, scope: str, mode: str,
                     wanted: str | None = None) -> dict:
        staged = scope == "staged"
        name_status = self.name_status(root, staged)
        if wanted:
            name_status = [i for i in name_status
                           if path_matches(i["path"], wanted)
                           or path_matches(i.get("fromPath", ""), wanted)]
        excluded = [i["path"] for i in name_status if i["denied"]]
        section: dict = {
            "files": name_status,
            "excludedSecretFiles": excluded,
            "truncated": False,
        }
        if mode in {"stat", "name"}:
            section["stat"] = self.diff_stat(root, staged, wanted)
            return section

        allowed = [i["path"] for i in name_status if not i["denied"]]
        patch, denied_content, truncated = self.collect_patch(
            allowed, lambda path: self.file_patch(root, staged, path))
        section["deniedContentFiles"] = denied_content
        section["patch"] = patch
        section["patchBytes"] = len(patch.encode("utf-8", errors="replace"))
        section["truncated"] = truncated
        return section

    def name_status(self, root: Path, staged: bool) -> list[dict]:
        args = ["diff", "--name-status", "--no-color"]
        if staged:
            args.append("--cached")
        args += ["--", "."]
        raw = self.run_git(root, args)
        items: list[dict] = []
        for line in raw.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            status = parts[0]
            path = parts[-1]
            denied = is_secret_path(path) or (len(parts) >= 3 and is_secret_path(parts[1]))
            item = {"status": status, "path": path, "denied": denied}
            if len(parts) >= 3:
                item["fromPath"] = parts[1]
            items.append(item)
            if len(items) >= STATUS_MAX_FILES:
                break
        return items

    def diff_stat(self, root: Path, staged: bool, wanted: str | None = None) -> str:
        args = ["diff", "--stat=120", "--summary", "--no-color"]
        if staged:
            args.append("--cached")
        args += ["--", f":(literal){wanted}" if wanted else "."]
        return self.run_git(root, args)

    def file_patch(self, root: Path, staged: bool, path: str) -> str:
        args = ["diff", "--no-color", "--unified=3"]
        if staged:
            args.append("--cached")
        args += ["--", f":(literal){path}"]
        return self.run_git(root, args)


def parse_branch_line(line: str) -> tuple[str | None, int, int]:
    # Examples: ## Team/Hassan...origin/Team/Hassan [ahead 1, behind 2]
    text = line[3:].strip()
    upstream = None
    ahead = behind = 0
    if "..." in text:
        upstream = text.split("...", 1)[1].split(" ", 1)[0]
    m = re.search(r"ahead (\d+)", text)
    if m:
        ahead = int(m.group(1))
    m = re.search(r"behind (\d+)", text)
    if m:
        behind = int(m.group(1))
    return upstream, ahead, behind


def state_name(xy: str) -> str:
    if xy == "??":
        return "untracked"
    if "U" in xy or xy in {"AA", "DD"}:
        return "unmerged"
    if xy[0] != " " and xy[1] != " ":
        return "staged_and_worktree"
    if xy[0] != " ":
        return "staged"
    return "worktree"


def validate_path_filter(raw: str | None) -> str | None:
    if raw in (None, ""):
        return None
    path = raw.replace("\\", "/").strip("/")
    parts = path.split("/")
    if (not path or path.startswith(":") or ".." in parts or "." in parts
            or any(part == "" for part in parts)):
        raise BridgeError(400, "bad_path", "path must be a plain repo-relative path")
    if is_secret_path(path):
        raise BridgeError(403, "denied_path", "path is secret-denied")
    return path


def path_matches(path: str, wanted: str) -> bool:
    return path == wanted or path.startswith(wanted + "/")


def is_secret_path(path: str) -> bool:
    normalized = path.replace("\\", "/")
    parts = [p for p in normalized.split("/") if p]
    for part in parts:
        for pattern in SECRET_PATTERNS:
            if fnmatch.fnmatchcase(part.lower(), pattern.lower()):
                return True
    return False


def make_handler(bridge: GitBridge):
    class Handler(BaseHTTPRequestHandler):
        server_version = "LocalBridgeGitLite/0.1"

        def log_message(self, format: str, *args) -> None:  # noqa: A002 - stdlib name
            return

        def do_GET(self) -> None:
            started = time.time()
            status = 200
            reason = "ok"
            try:
                self.require_source()
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                if parsed.path == "/health":
                    payload = bridge.health()
                elif parsed.path == "/repos":
                    self.require_enabled()
                    payload = bridge.repos()
                elif parsed.path == "/git/ls-files":
                    self.require_enabled()
                    payload = bridge.ls_files(first(query, "root"))
                elif parsed.path == "/git/file":
                    self.require_enabled()
                    payload = bridge.read_file(first(query, "root"), first(query, "path"))
                elif parsed.path == "/git/status":
                    self.require_enabled()
                    payload = bridge.status(first(query, "root"))
                elif parsed.path == "/git/log":
                    self.require_enabled()
                    payload = bridge.log(
                        first(query, "root"),
                        first(query, "n"),
                        first(query, "rev"),
                    )
                elif parsed.path == "/git/show":
                    self.require_enabled()
                    payload = bridge.show(
                        first(query, "root"),
                        first(query, "rev"),
                        first(query, "mode", "stat") or "stat",
                        first(query, "path"),
                    )
                elif parsed.path == "/git/diff":
                    self.require_enabled()
                    payload = bridge.diff(
                        first(query, "root"),
                        first(query, "mode", "stat") or "stat",
                        first(query, "scope", "both") or "both",
                        first(query, "path"),
                    )
                elif parsed.path == "/review/tools":
                    self.require_enabled()
                    from .reviewer import TOOL_REGISTRY
                    payload = {"tools": TOOL_REGISTRY}
                elif parsed.path == "/review/policy":
                    self.require_enabled()
                    reviewer = bridge.require_reviewer()
                    payload = reviewer.policy.public()
                    payload["mcp"] = reviewer.mcp.public()
                elif parsed.path == "/review/ledger":
                    self.require_enabled()
                    try:
                        limit = int(first(query, "limit", "50") or "50")
                    except ValueError:
                        raise BridgeError(400, "bad_limit", "limit must be an integer")
                    payload = bridge.require_reviewer().read_ledger(limit)
                else:
                    raise BridgeError(404, "not_found", "unknown endpoint")
                body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
                self.send_json(status, body)
            except BridgeError as exc:
                status = exc.status
                reason = exc.reason
                body = json.dumps(
                    {"ok": False, "reason": exc.reason, "message": exc.message}, ensure_ascii=False
                ).encode("utf-8")
                self.send_json(status, body)
            except Exception as exc:  # fail closed, no stack trace to caller
                status = 500
                reason = "internal_error"
                body = json.dumps(
                    {"ok": False, "reason": reason, "message": str(exc)}, ensure_ascii=False
                ).encode("utf-8")
                self.send_json(status, body)
            finally:
                audit = {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "source": self.client_address[0] if self.client_address else None,
                    "path": self.path,
                    "status": status,
                    "reason": reason,
                    "durationMs": round((time.time() - started) * 1000),
                }
                print(json.dumps(audit, ensure_ascii=False), flush=True)

        def do_POST(self) -> None:
            started = time.time()
            status = 200
            reason = "ok"
            try:
                self.require_source()
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                length = parse_content_length(
                    self.headers.get("Content-Length"))
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body_in = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    raise BridgeError(400, "bad_json", "body must be JSON")
                if not isinstance(body_in, dict):
                    raise BridgeError(400, "bad_json", "body must be a JSON object")
                if parsed.path == "/git/check-ignore":
                    self.require_enabled()
                    payload = bridge.check_ignore(first(query, "root"),
                                                  body_in.get("paths"))
                elif parsed.path in ("/review/verify", "/review/pack", "/review/run", "/review/mcp"):
                    self.require_enabled()
                    reviewer = bridge.require_reviewer()
                    from .reviewer import ORACLE_VERSION_DEFAULT, new_correlation_id
                    correlation = body_in.get("correlationId") or new_correlation_id()
                    if not isinstance(correlation, str) or len(correlation) > 64:
                        raise BridgeError(400, "bad_correlation_id",
                                          "correlationId must be a short string")
                    root_id = body_in.get("root") or first(query, "root")
                    oracle = body_in.get("oracleVersion") or ORACLE_VERSION_DEFAULT
                    if parsed.path == "/review/mcp":
                        payload = reviewer.mcp_query(
                            body_in.get("request") or body_in, correlation,
                            repo_mcp_config=body_in.get("repoMcpConfig"))
                    elif parsed.path == "/review/verify":
                        payload = reviewer.verify(root_id, body_in.get("checks"),
                                                  correlation)
                    elif parsed.path == "/review/pack":
                        payload = reviewer.evidence_pack(
                            root_id, correlation, rev=body_in.get("rev"),
                            scope=body_in.get("scope") or "both",
                            oracle_version=oracle)
                    else:
                        payload = reviewer.run_review(
                            root_id, body_in.get("checks"),
                            rev=body_in.get("rev"),
                            scope=body_in.get("scope") or "both",
                            loop_count=body_in.get("loopCount", 0),
                            oracle_version=oracle,
                            hassan_minutes=body_in.get("hassanMinutes"),
                            correlation_id=correlation,
                            mcp_requests=body_in.get("mcpRequests"),
                            repo_mcp_config=body_in.get("repoMcpConfig"))
                else:
                    raise BridgeError(404, "not_found", "unknown endpoint")
                body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
                self.send_json(status, body)
            except BridgeError as exc:
                status = exc.status
                reason = exc.reason
                body = json.dumps(
                    {"ok": False, "reason": exc.reason, "message": exc.message}, ensure_ascii=False
                ).encode("utf-8")
                self.send_json(status, body)
            except Exception as exc:
                status = 500
                reason = "internal_error"
                body = json.dumps(
                    {"ok": False, "reason": reason, "message": str(exc)}, ensure_ascii=False
                ).encode("utf-8")
                self.send_json(status, body)
            finally:
                audit = {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "source": self.client_address[0] if self.client_address else None,
                    "path": self.path,
                    "status": status,
                    "reason": reason,
                    "durationMs": round((time.time() - started) * 1000),
                }
                print(json.dumps(audit, ensure_ascii=False), flush=True)

        def require_source(self) -> None:
            source = self.client_address[0] if self.client_address else ""
            if bridge.allowed_sources and source not in bridge.allowed_sources:
                raise BridgeError(403, "denied_source", "source IP is not allowlisted")

        def require_enabled(self) -> None:
            if not bridge.enabled:
                raise BridgeError(503, "disabled", "bridge kill switch is off")

        def send_json(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

    return Handler


def first(query: dict[str, list[str]], key: str, default: str | None = None) -> str | None:
    values = query.get(key)
    return values[0] if values else default


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="LocalBridge M1-lite git status/diff server")
    parser.add_argument(
        "--root",
        action="append",
        default=None,
        help="git work tree root as id=path (repeatable); a bare path is id=generalclaims",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="bridge.json with roots: [{id, path}, ...]",
    )
    parser.add_argument("--bind", default="100.99.1.105", help="bind address (Hassan tailnet IP)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--allow",
        default="100.83.113.99",
        help="comma-separated source IPs allowed to call the bridge",
    )
    parser.add_argument("--disabled", action="store_true", help="start with kill switch off")
    parser.add_argument("--ledger", default=None,
                        help="append-only reviewer ledger JSONL path "
                             "(default: review-ledger.jsonl beside the config/cwd)")
    return parser.parse_args(argv)


def load_config(args: argparse.Namespace) -> dict:
    if args.config:
        return json.loads(Path(args.config).read_text(encoding="utf-8"))
    return {}


def load_roots(args: argparse.Namespace, config: dict | None = None) -> dict[str, Path]:
    roots: dict[str, Path] = {}
    if config is None:
        config = load_config(args)
    for entry in config.get("roots", []):
        roots[str(entry["id"])] = Path(str(entry["path"]))
    for item in args.root or []:
        if "=" in item:
            root_id, _, path = item.partition("=")
            roots[root_id.strip()] = Path(path.strip())
        else:
            roots["generalclaims"] = Path(item)
    if not roots:
        roots["generalclaims"] = Path(
            r"D:\Workspaces\ACIGNewWorld\GeneralClaimsProjs\GeneralClaimsOnlineServices")
    return roots


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    allowed = {item.strip() for item in args.allow.split(",") if item.strip()}
    enabled = not args.disabled and os.environ.get("LOCALBRIDGE_ENABLED", "1") != "0"
    config = load_config(args)
    roots = load_roots(args, config)
    from .mcp_client import McpConfig
    from .reviewer import Policy, Reviewer
    ledger = Path(args.ledger) if args.ledger else Path(
        config.get("ledgerPath") or "review-ledger.jsonl")
    bridge = GitBridge(roots, allowed, enabled)
    bridge.reviewer = Reviewer(bridge, Policy(config.get("reviewer")), ledger,
                               mcp_config=McpConfig(config.get("mcp")))
    server = ThreadingHTTPServer((args.bind, args.port), make_handler(bridge))
    print(
        json.dumps(
            {
                "service": "localbridge-git-lite",
                "version": VERSION,
                "bind": args.bind,
                "port": args.port,
                "roots": sorted(roots),
                "enabled": enabled,
            }
        ),
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("stopped", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
