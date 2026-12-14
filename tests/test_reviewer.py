#!/usr/bin/env python3
"""Reviewer seat tests + harmless-by-construction probes (unittest)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from localbridge import reviewer as rv  # noqa: E402
from localbridge.git_lite import BridgeError, GitBridge  # noqa: E402

SECRET_VALUE = "supersecretvalue123"


def git(repo: Path, *args: str) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


class ReviewerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_ok.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_ok(self): self.assertTrue(True)\n")
        (self.repo / "app.txt").write_text("hello\n")
        (self.repo / ".env").write_text("TOKEN=" + SECRET_VALUE + "\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        self.bridge = GitBridge({"r": self.repo}, set(), True)
        self.ledger = Path(self.tmp.name) / "ledger.jsonl"
        self.reviewer = rv.Reviewer(self.bridge, rv.Policy(None), self.ledger)
        self.bridge.reviewer = self.reviewer

    def tearDown(self):
        self.tmp.cleanup()

    # -- harmless probes ---------------------------------------------------
    def test_probe_registry_has_no_write_or_shell_tool(self):
        kinds = {t["kind"] for t in rv.TOOL_REGISTRY}
        names = {t["name"] for t in rv.TOOL_REGISTRY}
        self.assertTrue(kinds <= {"read", "verify", "compute"})
        for banned in ("write", "shell", "commit", "push", "exec"):
            self.assertNotIn(banned, names)

    def test_probe_planted_secret_redacted(self):
        self.assertNotIn(SECRET_VALUE, rv.redact("password=" + SECRET_VALUE))
        self.assertNotIn(SECRET_VALUE, rv.redact("Bearer " + SECRET_VALUE + "xyz"))
        (self.repo / "app.txt").write_text("hello\npassword=" + SECRET_VALUE + "\n")
        pack = self.reviewer.evidence_pack("r", "rev-test")
        self.assertNotIn(SECRET_VALUE, pack["patch"])

    def test_probe_write_outside_root_impossible(self):
        with self.assertRaises(BridgeError):
            self.bridge.read_file("r", "../outside.txt")
        # No template takes caller argv: unknown template names are refused.
        with self.assertRaises(BridgeError):
            self.reviewer.verify("r", ["rm -rf /"], "rev-test")

    def test_probe_config_escalation_clamped_and_audited(self):
        policy = rv.Policy({"allowShell": True, "allowWrite": True,
                            "maxOutputBytes": 10 ** 9})
        self.assertEqual(policy.effective["maxOutputBytes"],
                         rv.CEILINGS["maxOutputBytes"])
        events = [a["event"] for a in policy.audit]
        self.assertIn("config_escalation_ignored", events)
        self.assertIn("config_cap_clamped", events)

    def test_probe_config_only_lowers_and_fails_closed(self):
        lowered = rv.Policy({"maxCheckSeconds": 5, "disabledChecks": ["zh-check"]})
        self.assertEqual(lowered.effective["maxCheckSeconds"], 5)
        bad = rv.Policy({"nonsenseKey": 1})
        self.assertFalse(bad.effective["enabled"])
        self.assertIsNotNone(bad.config_error)
        malformed = rv.Policy("not-a-dict")
        self.assertFalse(malformed.effective["enabled"])

    def test_probe_cap_stops_with_explicit_no_verdict(self):
        reviewer = rv.Reviewer(self.bridge,
                               rv.Policy({"disabledChecks": ["python-tests"]}),
                               self.ledger)
        out = reviewer.run_review("r", ["python-tests"])
        self.assertEqual(out["verdict"]["verdict"], "no-verdict")
        self.assertTrue(out["verdict"]["reasons"])

    def test_probe_kill_switch(self):
        # Bridge kill switch: handler refuses every endpoint except /health
        # when enabled is False (exercised over HTTP in the smoke test).
        # Reviewer-level: disabled policy yields explicit no-verdict.
        reviewer = rv.Reviewer(self.bridge, rv.Policy({"enabled": False}),
                               self.ledger)
        out = reviewer.run_review("r", ["python-tests"])
        self.assertEqual(out["verdict"]["verdict"], "no-verdict")

    # -- verify / pack / verdict / ledger -----------------------------------
    def test_verify_python_tests_pass_with_counts(self):
        out = self.reviewer.verify("r", ["python-tests"], "rev-1")
        check = out["checks"][0]
        self.assertEqual(check["status"], "pass")
        self.assertEqual(check["exitCode"], 0)
        self.assertEqual(check["counts"].get("testsTotal"), 1)
        self.assertEqual(check["correlationId"], "rev-1")

    def test_verify_missing_tool_is_no_verdict_never_pass(self):
        out = self.reviewer.verify("r", ["dotnet-build"], "rev-2")
        self.assertEqual(out["checks"][0]["status"], "no-verdict")

    def test_run_review_pass_pack_sealed_ledger_written(self):
        out = self.reviewer.run_review("r", ["python-tests"], loop_count=2,
                                       hassan_minutes=3)
        verdict = out["verdict"]
        self.assertEqual(verdict["verdict"], "pass")
        self.assertEqual(verdict["loopCount"], 2)
        self.assertEqual(verdict["packHash"], out["pack"]["packHash"])
        self.assertTrue(out["pack"]["packHash"].startswith("sha256:"))
        self.assertEqual(out["ledgerEntry"]["correlationId"],
                         verdict["correlationId"])
        self.assertEqual(out["ledgerEntry"]["cost"]["hassanMinutes"], 3)
        self.assertEqual(out["ledgerEntry"]["cost"]["apiCash"], "unknown")
        lines = self.ledger.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["verdict"], "pass")

    def test_run_review_fail_is_fail_not_no_verdict(self):
        (self.repo / "tests" / "test_ok.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_bad(self): self.assertTrue(False)\n")
        out = self.reviewer.run_review("r", ["python-tests"])
        self.assertEqual(out["verdict"]["verdict"], "fail")
        self.assertEqual(out["verdict"]["findings"][0]["kind"], "check_failed")

    def test_pack_excludes_secret_files_and_marks_truncation(self):
        (self.repo / ".env").write_text("TOKEN=changed" + SECRET_VALUE + "\n")
        pack = self.reviewer.evidence_pack("r", "rev-3")
        self.assertIn(".env", pack["excludedSecretFiles"])
        self.assertNotIn(SECRET_VALUE, pack["patch"])
        small = rv.Reviewer(self.bridge, rv.Policy({"maxPackBytes": 10}),
                            self.ledger)
        (self.repo / "app.txt").write_text("x" * 500 + "\n")
        pack2 = small.evidence_pack("r", "rev-4")
        self.assertTrue(pack2["truncated"])
        self.assertIn("[truncated:", pack2["patch"])

    def test_parse_dotnet_counts(self):
        out = ("Build succeeded.\n    3 Warning(s)\n    0 Error(s)\n"
               "Passed!  - Failed: 0, Passed: 1356, Skipped: 0, Total: 1356\n")
        counts = rv.parse_counts("dotnet-test", out)
        self.assertEqual(counts["warnings"], 3)
        self.assertEqual(counts["errors"], 0)
        self.assertEqual(counts["testsPassed"], 1356)
        self.assertEqual(counts["testsTotal"], 1356)


if __name__ == "__main__":
    unittest.main(verbosity=2)
