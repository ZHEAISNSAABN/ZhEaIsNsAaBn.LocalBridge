#!/usr/bin/env python3
"""Reviewer seat: verify surface, evidence pack, verdict, ledger.

The reviewer seat is the first HarmlessHarness seat. It can run a fixed set
of verification templates against an allowlisted root and report verified,
structured results. It has no write tool and no shell tool: the tool
registry below is the complete list of what a caller can ask for, and every
entry is read/verify-only. Callers never supply argv.

Design rules (EGM decisions, 2026-12-13):
  - explicit verdict: pass / fail / no-verdict; never a silent pass
  - repo/bridge config only lowers permissions: it can tighten caps or
    disable checks, never raise them; escalation attempts are clamped and
    audited; malformed config fails closed (reviewer disabled)
  - one correlation ID end to end: trigger -> pack -> verify -> verdict
    -> ledger
  - ledger is append-only; unknown/opaque cost is a first-class value;
    three currencies: subscription-limit units, API cash, Hassan minutes
  - loop count (test/gate failure cycles to polished) is part of cost
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

VERDICT_SCHEMA_VERSION = "1.0"
PACK_SCHEMA_VERSION = "1.0"
ORACLE_VERSION_DEFAULT = "oracle/1.0"
LEDGER_SCHEMA_VERSION = "1.0"

# Hard ceilings. Config may only lower these.
CEILINGS = {
    "maxOutputBytes": 65536,
    "maxCheckSeconds": 1800,
    "maxTotalSeconds": 3600,
    "maxPackBytes": 262144,
}
DEFAULT_POLICY = {
    "enabled": True,
    "maxOutputBytes": 65536,
    "maxCheckSeconds": 900,
    "maxTotalSeconds": 1800,
    "maxPackBytes": 262144,
    "disabledChecks": [],
}
# Keys that would raise permissions if honored. Never honored; audited.
ESCALATION_KEYS = {
    "allowWrite", "allowShell", "allowCommit", "allowPush",
    "secretPatternsOff", "raiseCaps", "unlimited",
}

REDACT_RE = re.compile(
    r"(?i)((?:password|passwd|api[_-]?key|client[_-]?secret|secret|token)"
    r"\s*[:=]\s*)[^\s\"',;]+"
    r"|(bearer\s+)[A-Za-z0-9._\-]{12,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
    re.DOTALL,
)
ERROR_RE = re.compile(r"(?im)^.*\berror\s+[A-Z]{2,}\d+\b.*$|^\s*\d+\s+Error\(s\)")
WARNING_COUNT_RE = re.compile(r"(\d+)\s+Warning\(s\)")
ERROR_COUNT_RE = re.compile(r"(\d+)\s+Error\(s\)")
TEST_SUMMARY_RE = re.compile(
    r"(?:Passed|Failed|Skipped)[:!]\s*[- ]?\s*(\d+)|"
    r"Total tests:\s*(\d+)|Passed:\s*(\d+)|Failed:\s*(\d+)"
)
DOTNET_TEST_RE = re.compile(
    r"Passed!\s*-\s*Failed:\s*(\d+),\s*Passed:\s*(\d+),\s*Skipped:\s*(\d+),\s*Total:\s*(\d+)"
    r"|Failed!\s*-\s*Failed:\s*(\d+),\s*Passed:\s*(\d+),\s*Skipped:\s*(\d+),\s*Total:\s*(\d+)"
)


def redact(text: str) -> str:
    """Scrub secret-looking values from any output leaving the seat."""
    def _sub(m: re.Match) -> str:
        if m.group(1):
            return m.group(1) + "<redacted>"
        if m.group(2):
            return m.group(2) + "<redacted>"
        return "<redacted-private-key>"
    return REDACT_RE.sub(_sub, text)


def new_correlation_id() -> str:
    return "rev-" + uuid.uuid4().hex[:16]


class Policy:
    """Effective reviewer policy: defaults tightened by config, never raised."""

    def __init__(self, config: dict | None):
        self.audit: list[dict] = []
        self.config_error: str | None = None
        effective = dict(DEFAULT_POLICY)
        effective["disabledChecks"] = []
        if config is None:
            config = {}
        if not isinstance(config, dict):
            self.config_error = "reviewer config must be an object"
            effective["enabled"] = False
            self.effective = effective
            return
        for key, value in config.items():
            if key in ESCALATION_KEYS:
                self.audit.append({"event": "config_escalation_ignored",
                                   "key": key, "value": bool(value)})
                continue
            if key == "enabled":
                if not isinstance(value, bool):
                    self.config_error = "reviewer.enabled must be a boolean"
                    effective["enabled"] = False
                else:
                    effective["enabled"] = value
            elif key in CEILINGS:
                if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                    self.config_error = f"reviewer.{key} must be a positive integer"
                    effective["enabled"] = False
                    continue
                if value > CEILINGS[key]:
                    self.audit.append({"event": "config_cap_clamped", "key": key,
                                       "requested": value, "ceiling": CEILINGS[key]})
                    value = CEILINGS[key]
                effective[key] = min(effective[key], value) if key in effective else value
            elif key == "disabledChecks":
                if not isinstance(value, list) or not all(
                        isinstance(v, str) for v in value):
                    self.config_error = "reviewer.disabledChecks must be a list of strings"
                    effective["enabled"] = False
                else:
                    effective["disabledChecks"] = sorted(set(value))
            else:
                # Unknown keys fail closed: a typo must not silently widen
                # or narrow behavior the owner did not intend.
                self.config_error = f"unknown reviewer config key: {key}"
                effective["enabled"] = False
        if self.config_error:
            self.audit.append({"event": "config_fail_closed",
                               "error": self.config_error})
        self.effective = effective

    def public(self) -> dict:
        return {"policy": self.effective, "ceilings": CEILINGS,
                "configError": self.config_error, "audit": self.audit}


# --------------------------------------------------------------------------
# Verify templates. Fixed argv built here from the root only; the caller
# picks a template name, never a command. No shell anywhere.
# --------------------------------------------------------------------------

def _dotnet_target(root: Path) -> Path | None:
    for pattern in ("*.slnx", "*.sln", "*.csproj"):
        hits = sorted(p for p in root.glob(pattern) if p.is_file())
        if hits:
            return hits[0]
    return None


def _argv_dotnet_build(root: Path) -> list[str] | None:
    target = _dotnet_target(root)
    if target is None or shutil.which("dotnet") is None:
        return None
    return ["dotnet", "build", str(target), "--nologo", "-v", "minimal"]


def _argv_dotnet_test(root: Path) -> list[str] | None:
    target = _dotnet_target(root)
    if target is None or shutil.which("dotnet") is None:
        return None
    return ["dotnet", "test", str(target), "--nologo", "-v", "minimal"]


def _argv_zh_check(root: Path) -> list[str] | None:
    zh = shutil.which("zh")
    return [zh, "check"] if zh else None


def _argv_zh_doctor(root: Path) -> list[str] | None:
    zh = shutil.which("zh")
    return [zh, "doctor"] if zh else None


def _argv_python_tests(root: Path) -> list[str] | None:
    if not (root / "tests").is_dir():
        return None
    return [sys.executable, "-m", "unittest", "discover", "-s", "tests"]


TEMPLATES = {
    "dotnet-build": _argv_dotnet_build,
    "dotnet-test": _argv_dotnet_test,
    "zh-check": _argv_zh_check,
    "zh-doctor": _argv_zh_doctor,
    "python-tests": _argv_python_tests,
}

# The complete tool registry of the reviewer seat. Read/verify only:
# there is deliberately no write, commit, push, or shell entry, and a
# probe test asserts that.
TOOL_REGISTRY = [
    {"name": "git-read", "kind": "read"},
    {"name": "verify", "kind": "verify", "templates": sorted(TEMPLATES)},
    {"name": "mcp-read", "kind": "read",
     "templates": ["tables", "columns", "row-count", "sample-rows",
                   "migration-history", "free-select(approved)"]},
    {"name": "evidence-pack", "kind": "read"},
    {"name": "verdict", "kind": "compute"},
    {"name": "ledger-read", "kind": "read"},
]


def parse_counts(check: str, output: str) -> dict:
    counts: dict = {}
    m = ERROR_COUNT_RE.search(output)
    if m:
        counts["errors"] = int(m.group(1))
    m = WARNING_COUNT_RE.search(output)
    if m:
        counts["warnings"] = int(m.group(1))
    m = DOTNET_TEST_RE.search(output)
    if m:
        groups = [g for g in m.groups() if g is not None]
        if len(groups) == 4:
            counts["testsFailed"] = int(groups[0])
            counts["testsPassed"] = int(groups[1])
            counts["testsSkipped"] = int(groups[2])
            counts["testsTotal"] = int(groups[3])
    m = re.search(r"Ran (\d+) tests?", output)
    if m:
        counts["testsTotal"] = int(m.group(1))
    if "OK" in output and check == "python-tests":
        counts.setdefault("testsFailed", 0)
    m = re.search(r"FAILED \(failures=(\d+)", output)
    if m:
        counts["testsFailed"] = int(m.group(1))
    return counts


class Reviewer:
    def __init__(self, bridge, policy: Policy, ledger_path: Path | None,
                 mcp_config=None):
        self.bridge = bridge
        self.policy = policy
        self.ledger_path = ledger_path
        from .mcp_client import McpConfig
        self.mcp = mcp_config if mcp_config is not None else McpConfig(None)
        self.audit: list[dict] = list(policy.audit) + list(self.mcp.audit)

    # -- verify ------------------------------------------------------------
    def verify(self, root_id: str | None, checks: list,
               correlation_id: str) -> dict:
        root_id, root = self.bridge.require_root(root_id)
        if not isinstance(checks, list) or not checks or not all(
                isinstance(c, str) for c in checks):
            raise self.bridge_error(400, "bad_checks",
                                    "checks must be a non-empty list of template names")
        unknown = [c for c in checks if c not in TEMPLATES]
        if unknown:
            raise self.bridge_error(
                400, "unknown_check",
                f"unknown check template(s): {unknown}; known: {sorted(TEMPLATES)}")
        pol = self.policy.effective
        results = []
        started = time.time()
        for check in checks:
            result = self._run_check(root, check, pol, started)
            result["correlationId"] = correlation_id
            results.append(result)
            self.audit.append({"event": "verify", "correlationId": correlation_id,
                               "rootId": root_id, "check": check,
                               "status": result["status"]})
        return {"rootId": root_id, "correlationId": correlation_id,
                "checks": results}

    def _run_check(self, root: Path, check: str, pol: dict,
                   run_started: float) -> dict:
        base = {"check": check, "exitCode": None, "durationMs": 0,
                "counts": {}, "output": "", "outputTruncated": False}
        if not pol["enabled"]:
            return {**base, "status": "no-verdict",
                    "reason": self.policy.config_error or "reviewer disabled by config"}
        if check in pol["disabledChecks"]:
            return {**base, "status": "no-verdict",
                    "reason": "check disabled by config (only-lowers)"}
        elapsed = time.time() - run_started
        if elapsed >= pol["maxTotalSeconds"]:
            return {**base, "status": "no-verdict",
                    "reason": "total verify budget cap reached"}
        argv = TEMPLATES[check](root)
        if argv is None:
            return {**base, "status": "no-verdict",
                    "reason": "tool or target not available for this root"}
        timeout = min(pol["maxCheckSeconds"],
                      max(1, int(pol["maxTotalSeconds"] - elapsed)))
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["DOTNET_CLI_TELEMETRY_OPTOUT"] = "1"
        env["DOTNET_NOLOGO"] = "1"
        started = time.time()
        try:
            proc = subprocess.run(argv, cwd=str(root), stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, timeout=timeout,
                                  env=env, check=False)
            raw = proc.stdout.decode("utf-8", errors="replace")
            exit_code = proc.returncode
            status = "pass" if exit_code == 0 else "fail"
            reason = None
        except subprocess.TimeoutExpired as exc:
            raw = (exc.stdout or b"").decode("utf-8", errors="replace")
            exit_code = None
            status = "no-verdict"
            reason = f"check timed out after {timeout}s (cap)"
        except OSError as exc:
            return {**base, "status": "no-verdict",
                    "reason": f"could not start tool: {exc}"}
        raw = redact(raw)
        encoded = raw.encode("utf-8", errors="replace")
        truncated = len(encoded) > pol["maxOutputBytes"]
        if truncated:
            raw = encoded[:pol["maxOutputBytes"]].decode("utf-8", errors="replace")
            raw += "\n[truncated: output cap reached]"
        return {**base, "status": status, "reason": reason,
                "exitCode": exit_code,
                "durationMs": round((time.time() - started) * 1000),
                "counts": parse_counts(check, raw),
                "output": raw, "outputTruncated": truncated}

    # -- evidence pack -------------------------------------------------------
    def evidence_pack(self, root_id: str | None, correlation_id: str,
                      rev: str | None = None, scope: str = "both",
                      oracle_version: str = ORACLE_VERSION_DEFAULT,
                      verify_results: dict | None = None,
                      mcp_evidence: list | None = None) -> dict:
        if rev:
            diff = self.bridge.show(root_id, rev, "patch")
            changed = diff["files"]
            patch = diff["patch"]
            truncated = diff["truncated"]
            excluded = diff["excludedSecretFiles"]
            denied = diff["deniedContentFiles"]
            head = diff["commit"]
        else:
            diff = self.bridge.diff(root_id, "patch", scope)
            changed, patches, excluded, denied = [], [], [], []
            truncated = False
            for section in diff["sections"].values():
                changed.extend(section["files"])
                patches.append(section["patch"])
                excluded.extend(section["excludedSecretFiles"])
                denied.extend(section["deniedContentFiles"])
                truncated = truncated or section["truncated"]
            patch = "".join(patches)
            head = self.bridge.status(root_id)["head"]
        patch = redact(patch)
        cap = self.policy.effective["maxPackBytes"]
        encoded = patch.encode("utf-8", errors="replace")
        if len(encoded) > cap:
            patch = encoded[:cap].decode("utf-8", errors="replace")
            patch += "\n[truncated: evidence pack cap reached]"
            truncated = True
        pack = {
            "packSchemaVersion": PACK_SCHEMA_VERSION,
            "correlationId": correlation_id,
            "rootId": root_id,
            "head": head,
            "rev": rev,
            "scope": None if rev else scope,
            "oracleVersion": oracle_version,
            "changedFiles": changed,
            "patch": patch,
            "patchBytes": len(patch.encode("utf-8", errors="replace")),
            "truncated": truncated,
            "excludedSecretFiles": sorted(set(excluded)),
            "deniedContentFiles": sorted(set(denied)),
            "verify": verify_results,
            "mcpEvidence": mcp_evidence or [],
            "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        pack["packHash"] = self._seal(pack)
        self.audit.append({"event": "evidence_pack",
                           "correlationId": correlation_id,
                           "packHash": pack["packHash"],
                           "truncated": truncated})
        return pack

    @staticmethod
    def _seal(pack: dict) -> str:
        canonical = json.dumps(
            {k: v for k, v in pack.items() if k != "packHash"},
            sort_keys=True, ensure_ascii=False).encode("utf-8")
        return "sha256:" + hashlib.sha256(canonical).hexdigest()

    # -- verdict + ledger ----------------------------------------------------
    def run_review(self, root_id: str | None, checks: list,
                   rev: str | None = None, scope: str = "both",
                   loop_count: int = 0,
                   oracle_version: str = ORACLE_VERSION_DEFAULT,
                   hassan_minutes: float | None = None,
                   correlation_id: str | None = None,
                   mcp_requests: list | None = None,
                   repo_mcp_config: dict | None = None) -> dict:
        if not isinstance(loop_count, int) or isinstance(loop_count, bool) \
                or loop_count < 0:
            raise self.bridge_error(400, "bad_loop_count",
                                    "loopCount must be a non-negative integer")
        correlation_id = correlation_id or new_correlation_id()
        started_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        verify = self.verify(root_id, checks, correlation_id)
        mcp_evidence = self._run_mcp_requests(mcp_requests, correlation_id,
                                              repo_mcp_config)
        pack = self.evidence_pack(root_id, correlation_id, rev=rev,
                                  scope=scope, oracle_version=oracle_version,
                                  verify_results=verify,
                                  mcp_evidence=mcp_evidence)
        findings, reasons = [], []
        statuses = [c["status"] for c in verify["checks"]]
        for c in verify["checks"]:
            if c["status"] == "fail":
                findings.append({"check": c["check"], "kind": "check_failed",
                                 "exitCode": c["exitCode"],
                                 "counts": c["counts"]})
            elif c["status"] == "no-verdict":
                reasons.append(f"{c['check']}: {c['reason']}")
        if pack["truncated"]:
            reasons.append("evidence pack truncated; verdict would be partial")
        for ev in mcp_evidence:
            if ev["status"] != "ok":
                reasons.append(
                    f"evidence unavailable: {ev['serverId']} "
                    f"({ev.get('template') or 'free-select'}): {ev.get('reason')}")
            elif ev.get("truncated"):
                reasons.append(
                    f"MCP evidence truncated by cap: {ev['serverId']} "
                    f"({ev.get('template') or 'free-select'})")
        if "fail" in statuses:
            verdict = "fail"
        elif "no-verdict" in statuses or pack["truncated"] or not statuses \
                or any(ev["status"] != "ok" or ev.get("truncated")
                       for ev in mcp_evidence):
            verdict = "no-verdict"
            if not reasons:
                reasons.append("no checks produced a verdict")
        else:
            verdict = "pass"
        gate_versions = {}
        for c in verify["checks"]:
            if c["check"].startswith("zh-"):
                m = re.search(r"(?:zh|slopthreshold)[^\n]*?(\d+\.\d+\.\d+)",
                              c["output"], re.IGNORECASE)
                gate_versions["zh"] = m.group(1) if m else "unknown"
        verdict_doc = {
            "verdictSchemaVersion": VERDICT_SCHEMA_VERSION,
            "correlationId": correlation_id,
            "verdict": verdict,
            "advisory": True,
            "reasons": reasons,
            "findings": findings,
            "loopCount": loop_count,
            "oracleVersion": oracle_version,
            "gateVersions": gate_versions,
            "packHash": pack["packHash"],
            "rootId": root_id,
            "head": pack["head"],
            "startedAt": started_at,
            "finishedAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        ledger_entry = {
            "ledgerSchemaVersion": LEDGER_SCHEMA_VERSION,
            "correlationId": correlation_id,
            "ts": verdict_doc["finishedAt"],
            "rootId": root_id,
            "head": pack["head"],
            "verdict": verdict,
            "oracleVersion": oracle_version,
            "gateVersions": gate_versions,
            "loopCount": loop_count,
            "packHash": pack["packHash"],
            "mcpCalls": [{"serverId": ev["serverId"],
                          "template": ev.get("template"),
                          "freeSelect": ev.get("freeSelect", False),
                          "approvedBy": ev.get("approvedBy"),
                          "status": ev["status"],
                          "paramsHash": ev.get("paramsHash"),
                          "rows": ev.get("rows"), "bytes": ev.get("bytes"),
                          "durationMs": ev.get("durationMs"),
                          "truncated": ev.get("truncated", False)}
                         for ev in mcp_evidence],
            "checks": [{"check": c["check"], "status": c["status"],
                        "exitCode": c["exitCode"],
                        "durationMs": c["durationMs"],
                        "counts": c["counts"]} for c in verify["checks"]],
            # Three currencies; unknown/opaque is recorded, never zero.
            "cost": {
                "subscriptionLimitUnits": "unknown",
                "apiCash": "unknown",
                "hassanMinutes": hassan_minutes if hassan_minutes is not None
                else "unknown",
            },
        }
        self._append_ledger(ledger_entry)
        self.audit.append({"event": "verdict", "correlationId": correlation_id,
                           "verdict": verdict})
        return {"verdict": verdict_doc, "pack": pack, "ledgerEntry": ledger_entry}

    # -- MCP read evidence ---------------------------------------------------
    def _run_mcp_requests(self, requests, correlation_id, repo_mcp_config):
        if not requests:
            return []
        if not isinstance(requests, list):
            raise self.bridge_error(400, "bad_mcp_requests",
                                    "mcpRequests must be a list")
        caps, _, _ = self.mcp.lowered_view(repo_mcp_config)
        evidence = []
        for index, request in enumerate(requests):
            if index >= caps["maxCallsPerReview"]:
                evidence.append({
                    "serverId": str(request.get("server", "?"))
                    if isinstance(request, dict) else "?",
                    "template": request.get("template")
                    if isinstance(request, dict) else None,
                    "status": "unavailable", "truncated": False,
                    "reason": "per-review MCP call budget cap reached",
                    "correlationId": correlation_id})
                continue
            evidence.append(self.mcp_query(request, correlation_id,
                                           repo_mcp_config))
        return evidence

    def mcp_query(self, request, correlation_id: str,
                  repo_mcp_config: dict | None = None) -> dict:
        """One policy-gated read-only MCP query. Refusals are explicit."""
        from .mcp_client import (McpRefused, StdioMcpClient,
                                 build_template_sql, extract_text,
                                 guard_free_select, _params_hash)
        started = time.time()
        if not isinstance(request, dict):
            raise self.bridge_error(400, "bad_mcp_request",
                                    "MCP request must be an object")
        server_id = request.get("server")
        template = request.get("template")
        params = request.get("params") or {}
        base = {"serverId": server_id, "template": template,
                "freeSelect": template is None,
                "correlationId": correlation_id, "untrusted": True,
                "source": f"mcp:{server_id}", "truncated": False,
                "paramsHash": _params_hash(params if isinstance(params, dict)
                                           else {})}

        def done(status, reason=None, text="", rows=None):
            result = {**base, "status": status, "reason": reason,
                      "text": text, "rows": rows,
                      "bytes": len(text.encode("utf-8", errors="replace")),
                      "durationMs": round((time.time() - started) * 1000)}
            self.audit.append({"event": "mcp_query",
                               "correlationId": correlation_id,
                               "serverId": server_id, "template": template,
                               "status": status,
                               "paramsHash": base["paramsHash"]})
            return result

        caps, disabled, repo_audit = self.mcp.lowered_view(repo_mcp_config)
        self.audit.extend(repo_audit)
        if not self.policy.effective["enabled"]:
            return done("unavailable", "reviewer disabled by config")
        if not caps["enabled"]:
            return done("unavailable",
                        self.mcp.config_error or "MCP disabled by config")
        server = self.mcp.servers.get(server_id)
        if server is None:
            return done("refused", f"server not allowlisted: {server_id}")
        if not server["enabled"] or server_id in disabled:
            return done("unavailable", f"server disabled: {server_id}")
        try:
            if template is not None:
                sql = build_template_sql(server["kind"], template, params,
                                         caps["maxRows"])
            else:
                approved_by = request.get("approvedBy")
                if not isinstance(approved_by, str) or not approved_by.strip():
                    return done("refused",
                                "free SELECT requires explicit per-review "
                                "approval (approvedBy)")
                base["approvedBy"] = approved_by
                sql = guard_free_select(server["kind"], request.get("sql"),
                                        caps["maxRows"])
        except McpRefused as exc:
            return done("refused", str(exc))
        try:
            with StdioMcpClient(server, caps["maxSeconds"]) as client:
                tools = {t.get("name") for t in client.list_tools()}
                if "query" not in tools:
                    return done("unavailable",
                                "MCP server does not expose a query tool")
                result = client.call_tool("query", {"sql": sql})
        except McpRefused as exc:
            return done("unavailable", str(exc))
        except OSError as exc:
            return done("unavailable", f"could not start MCP server: {exc}")
        text, is_error = extract_text(result)
        text = redact(text)
        lines = text.splitlines()
        truncated = False
        if len(lines) > caps["maxRows"] + 1:
            lines = lines[:caps["maxRows"] + 1]
            truncated = True
        text = "\n".join(lines)
        encoded = text.encode("utf-8", errors="replace")
        if len(encoded) > caps["maxBytes"]:
            text = encoded[:caps["maxBytes"]].decode("utf-8", errors="replace")
            truncated = True
        if truncated:
            text += "\n[truncated: MCP cap reached]"
        out = done("error" if is_error else "ok",
                   text.splitlines()[0][:200] if is_error and text else None,
                   text, rows=max(0, len(lines) - 1) if lines else 0)
        out["truncated"] = truncated
        return out

    def _append_ledger(self, entry: dict) -> None:
        if self.ledger_path is None:
            return
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.ledger_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def read_ledger(self, limit: int = 50) -> dict:
        entries = []
        if self.ledger_path is not None and self.ledger_path.exists():
            lines = self.ledger_path.read_text(
                encoding="utf-8", errors="replace").splitlines()
            for line in lines[-max(1, min(limit, 500)):]:
                try:
                    entries.append(json.loads(line))
                except ValueError:
                    entries.append({"corruptLine": True})
        return {"count": len(entries), "entries": entries}

    def bridge_error(self, status: int, reason: str, message: str):
        from .git_lite import BridgeError
        return BridgeError(status, reason, message)
