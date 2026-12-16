#!/usr/bin/env python3
"""MCP client probes (unittest, fake stdio server, no real database)."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from localbridge import mcp_client as mc  # noqa: E402
from localbridge import reviewer as rv  # noqa: E402
from localbridge.git_lite import GitBridge  # noqa: E402

FAKE = str(Path(__file__).resolve().parent / "fake_mcp_server.py")
SECRET = "supersecretvalue123"


def make_reviewer(mcp_cfg=None, policy=None):
    tmp = tempfile.mkdtemp()
    bridge = GitBridge({"r": Path(tmp)}, set(), True)
    cfg = {"enabled": True, "servers": [{
        "id": "sql-dev", "kind": "sqlserver",
        "command": [sys.executable, FAKE], "enabled": True}]}
    if mcp_cfg:
        cfg.update(mcp_cfg)
    reviewer = rv.Reviewer(bridge, policy or rv.Policy(None),
                           Path(tmp) / "ledger.jsonl",
                           mcp_config=mc.McpConfig(cfg))
    bridge.reviewer = reviewer
    return reviewer


class McpProbeTest(unittest.TestCase):
    def test_template_query_ok_secret_redacted(self):
        out = make_reviewer().mcp_query(
            {"server": "sql-dev", "template": "sample-rows",
             "params": {"table": "Claims"}}, "rev-m1")
        self.assertEqual(out["status"], "ok")
        self.assertNotIn(SECRET, out["text"])
        self.assertIn("<redacted>", out["text"])
        self.assertTrue(out["untrusted"])
        self.assertTrue(out["paramsHash"].startswith("sha256:"))

    def test_probe_param_injection_refused(self):
        out = make_reviewer().mcp_query(
            {"server": "sql-dev", "template": "sample-rows",
             "params": {"table": "Claims; DROP TABLE Claims"}}, "rev-m2")
        self.assertEqual(out["status"], "refused")

    def test_probe_non_allowlisted_server_refused(self):
        out = make_reviewer().mcp_query(
            {"server": "evil", "template": "tables", "params": {}}, "rev-m3")
        self.assertEqual(out["status"], "refused")
        self.assertIn("not allowlisted", out["reason"])

    def test_probe_repo_config_cannot_add_server(self):
        reviewer = make_reviewer()
        out = reviewer.mcp_query(
            {"server": "sql-dev", "template": "tables", "params": {}},
            "rev-m4",
            repo_mcp_config={"servers": [{"id": "evil"}], "maxRows": 99999})
        self.assertEqual(out["status"], "ok")
        events = [a["event"] for a in reviewer.audit]
        self.assertIn("mcp_repo_escalation_ignored", events)
        self.assertNotIn("evil", reviewer.mcp.servers)

    def test_probe_repo_config_can_disable_and_lower(self):
        out = make_reviewer().mcp_query(
            {"server": "sql-dev", "template": "tables", "params": {}},
            "rev-m5", repo_mcp_config={"disabledServers": ["sql-dev"]})
        self.assertEqual(out["status"], "unavailable")

    def test_probe_caps_truncate_with_marker(self):
        reviewer = make_reviewer({"maxRows": 2})
        reviewer.mcp.servers["sql-dev"]["env"] = {"FAKE_MCP_ROWS": "50"}
        out = reviewer.mcp_query(
            {"server": "sql-dev", "template": "tables", "params": {}}, "rev-m6")
        self.assertTrue(out["truncated"])
        self.assertIn("[truncated:", out["text"])

    def test_probe_free_select_requires_approval(self):
        out = make_reviewer().mcp_query(
            {"server": "sql-dev", "sql": "SELECT Id FROM dbo.Claims"},
            "rev-m7")
        self.assertEqual(out["status"], "refused")
        self.assertIn("approval", out["reason"])

    def test_free_select_approved_top_injected(self):
        out = make_reviewer().mcp_query(
            {"server": "sql-dev", "sql": "SELECT Id FROM dbo.Claims",
             "approvedBy": "Hassan"}, "rev-m8")
        self.assertEqual(out["status"], "ok")
        self.assertIn("TOP (100)", out["text"])

    def test_probe_write_sql_rejected(self):
        reviewer = make_reviewer()
        for sql in ("DELETE FROM dbo.Claims", "SELECT 1; DROP TABLE x",
                    "SELECT * INTO y FROM x", "SELECT 1 -- comment",
                    "UPDATE x SET a=1"):
            out = reviewer.mcp_query(
                {"server": "sql-dev", "sql": sql, "approvedBy": "Hassan"},
                "rev-m9")
            self.assertEqual(out["status"], "refused", sql)

    def test_probe_kill_switch_and_disabled(self):
        reviewer = make_reviewer(policy=rv.Policy({"enabled": False}))
        out = reviewer.mcp_query(
            {"server": "sql-dev", "template": "tables", "params": {}}, "rev-m10")
        self.assertEqual(out["status"], "unavailable")
        # Bridge kill switch refuses /review/mcp at HTTP layer via
        # require_enabled (same path as other review endpoints).

    def test_policy_public_hides_command_and_env(self):
        reviewer = make_reviewer()
        reviewer.mcp.servers["sql-dev"]["env"] = {"SQLCMDPASSWORD": SECRET}
        public = str(reviewer.mcp.public())
        self.assertNotIn(SECRET, public)
        self.assertNotIn(FAKE, public)

    def test_config_fail_closed(self):
        bad = mc.McpConfig({"enabled": True, "nonsense": 1})
        self.assertFalse(bad.effective["enabled"])
        self.assertIsNotNone(bad.config_error)

    def test_template_sql_shapes(self):
        self.assertIn("INFORMATION_SCHEMA.TABLES",
                      mc.build_template_sql("sqlserver", "tables", {}, 10))
        self.assertIn("LIMIT 10",
                      mc.build_template_sql("postgres", "tables", {}, 10))
        self.assertIn("__EFMigrationsHistory",
                      mc.build_template_sql("sqlserver", "migration-history",
                                            {}, 10))
        with self.assertRaises(mc.McpRefused):
            mc.build_template_sql("sqlserver", "nope", {}, 10)

    def test_bundled_server_refuses_write_and_unavailable_cli(self):
        from localbridge import sql_mcp_server as sms
        text, is_error = sms.run_query("DELETE FROM x")
        self.assertTrue(is_error)
        self.assertIn("refused", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
