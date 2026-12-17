#!/usr/bin/env python3
"""MCP client probes (unittest, fake stdio server, no real database)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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

    def test_template_identifiers_dialect_quoted(self):
        params = {"schema": "sales", "table": "Orders"}
        self.assertEqual(
            mc.build_template_sql("sqlserver", "row-count", params, 10),
            "SELECT COUNT(*) AS row_count FROM [sales].[Orders]")
        self.assertEqual(
            mc.build_template_sql("postgres", "row-count", params, 10),
            'SELECT COUNT(*) AS row_count FROM "sales"."Orders"')
        self.assertEqual(
            mc.build_template_sql("sqlserver", "sample-rows", params, 10),
            "SELECT TOP (10) * FROM [sales].[Orders]")
        self.assertEqual(
            mc.build_template_sql("postgres", "sample-rows", params, 10),
            'SELECT * FROM "sales"."Orders" LIMIT 10')

    def test_columns_literals_quote_doubled(self):
        sql = mc.build_template_sql(
            "sqlserver", "columns", {"schema": "dbo", "table": "Orders"}, 10)
        self.assertIn("TABLE_SCHEMA = 'dbo' AND TABLE_NAME = 'Orders'", sql)
        sql = mc.build_template_sql(
            "postgres", "columns", {"schema": "public", "table": "orders"}, 10)
        self.assertIn("table_schema = 'public' AND table_name = 'orders'", sql)

    def test_quoting_helpers_escape_closing_quote(self):
        # Defense in depth: helpers neutralize hostile input even though
        # IDENT_RE validation refuses it before construction.
        self.assertEqual(mc.quote_identifier("sqlserver", "a]b"), "[a]]b]")
        self.assertEqual(mc.quote_identifier("postgres", 'a"b'), '"a""b"')
        self.assertEqual(mc.quote_literal("a'b"), "'a''b'")
        with self.assertRaises(mc.McpRefused):
            mc.build_template_sql("sqlserver", "row-count",
                                  {"table": "a]b"}, 10)

    def test_bundled_server_refuses_write_and_unavailable_cli(self):
        from localbridge import sql_mcp_server as sms
        text, is_error = sms.run_query("DELETE FROM x")
        self.assertTrue(is_error)
        self.assertIn("refused", text)


class SqlArgvTest(unittest.TestCase):
    """argv[0] is the executable; flags follow in order; no password."""

    def _argv(self, exe, env):
        from localbridge import sql_mcp_server as sms
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(sms.shutil, "which", return_value=exe):
            return sms._argv("SELECT 1")

    def test_psql_argv_executable_first_full_config(self):
        argv = self._argv("/usr/bin/psql", {
            "LOCALBRIDGE_DB_KIND": "postgres",
            "LOCALBRIDGE_DB_SERVER": "dbhost",
            "LOCALBRIDGE_DB_NAME": "appdb",
            "LOCALBRIDGE_DB_USER": "reader",
            "LOCALBRIDGE_DB_PORT": "5433",
            "PGPASSWORD": SECRET,
        })
        self.assertEqual(argv[0], "/usr/bin/psql")
        self.assertEqual(argv, [
            "/usr/bin/psql", "-h", "dbhost", "-p", "5433",
            "-U", "reader", "-d", "appdb", "-v", "ON_ERROR_STOP=1",
            "-A", "-F", "\t", "-c", "SELECT 1"])
        self.assertNotIn(SECRET, argv)

    def test_psql_argv_partial_config(self):
        argv = self._argv("/usr/bin/psql", {
            "LOCALBRIDGE_DB_KIND": "postgres",
            "LOCALBRIDGE_DB_SERVER": "",
            "LOCALBRIDGE_DB_NAME": "appdb",
            "LOCALBRIDGE_DB_USER": "",
            "LOCALBRIDGE_DB_PORT": "",
        })
        self.assertEqual(argv[0], "/usr/bin/psql")
        self.assertEqual(argv, [
            "/usr/bin/psql", "-d", "appdb", "-v", "ON_ERROR_STOP=1",
            "-A", "-F", "\t", "-c", "SELECT 1"])

    def test_sqlcmd_argv_executable_first_with_user(self):
        argv = self._argv("/usr/bin/sqlcmd", {
            "LOCALBRIDGE_DB_KIND": "sqlserver",
            "LOCALBRIDGE_DB_SERVER": "dbhost",
            "LOCALBRIDGE_DB_NAME": "appdb",
            "LOCALBRIDGE_DB_USER": "reader",
            "SQLCMDPASSWORD": SECRET,
        })
        self.assertEqual(argv[0], "/usr/bin/sqlcmd")
        self.assertEqual(argv, [
            "/usr/bin/sqlcmd", "-S", "dbhost", "-d", "appdb",
            "-U", "reader", "-b", "-W", "-s", "\t", "-Q", "SELECT 1"])
        self.assertNotIn(SECRET, argv)

    def test_sqlcmd_argv_trusted_connection_without_user(self):
        argv = self._argv("/usr/bin/sqlcmd", {
            "LOCALBRIDGE_DB_KIND": "sqlserver",
            "LOCALBRIDGE_DB_SERVER": "dbhost",
            "LOCALBRIDGE_DB_NAME": "appdb",
            "LOCALBRIDGE_DB_USER": "",
        })
        self.assertEqual(argv[0], "/usr/bin/sqlcmd")
        self.assertEqual(argv, [
            "/usr/bin/sqlcmd", "-S", "dbhost", "-d", "appdb", "-E",
            "-b", "-W", "-s", "\t", "-Q", "SELECT 1"])



class FreeSelectCapClampTest(unittest.TestCase):
    """B2/B6: an existing TOP/LIMIT must be clamped to max_rows, not trusted."""

    def test_sqlserver_parenthesized_top_clamped(self):
        out = mc.guard_free_select(
            "sqlserver", "SELECT TOP (999999) Id FROM dbo.Claims", 100)
        self.assertEqual(out, "SELECT TOP (100) Id FROM dbo.Claims")

    def test_sqlserver_bare_top_clamped(self):
        out = mc.guard_free_select(
            "sqlserver", "SELECT TOP 999999 Id FROM dbo.Claims", 100)
        self.assertEqual(out, "SELECT TOP (100) Id FROM dbo.Claims")

    def test_sqlserver_top_below_cap_preserved(self):
        out = mc.guard_free_select(
            "sqlserver", "SELECT TOP (5) Id FROM dbo.Claims", 100)
        self.assertEqual(out, "SELECT TOP (5) Id FROM dbo.Claims")

    def test_sqlserver_inner_top_does_not_replace_outer_cap(self):
        out = mc.guard_free_select(
            "sqlserver",
            "SELECT * FROM dbo.Claims c JOIN "
            "(SELECT TOP (999999) Id FROM dbo.Other) o ON o.Id = c.Id",
            100)
        self.assertTrue(out.startswith("SELECT TOP (100) * FROM"), out)
        self.assertIn("(SELECT TOP (100) Id", out)

    def test_sqlserver_column_named_top_still_capped(self):
        out = mc.guard_free_select("sqlserver", "SELECT top FROM dbo.Claims", 100)
        self.assertEqual(out, "SELECT TOP (100) top FROM dbo.Claims")

    def test_sqlserver_top_percent_refused(self):
        with self.assertRaises(mc.McpRefused):
            mc.guard_free_select(
                "sqlserver", "SELECT TOP (100) PERCENT Id FROM dbo.Claims", 100)

    def test_sqlserver_top_expression_refused(self):
        with self.assertRaises(mc.McpRefused):
            mc.guard_free_select(
                "sqlserver", "SELECT TOP (100 + 999999) Id FROM dbo.Claims", 100)

    def test_postgres_limit_clamped(self):
        out = mc.guard_free_select(
            "postgres", "SELECT id FROM claims LIMIT 999999", 100)
        self.assertEqual(out, "SELECT id FROM claims LIMIT 100")

    def test_postgres_parenthesized_limit_clamped(self):
        out = mc.guard_free_select(
            "postgres", "SELECT id FROM claims LIMIT (999999)", 100)
        self.assertEqual(out, "SELECT id FROM claims LIMIT 100")

    def test_postgres_limit_below_cap_preserved(self):
        out = mc.guard_free_select(
            "postgres", "SELECT id FROM claims LIMIT 5", 100)
        self.assertEqual(out, "SELECT id FROM claims LIMIT 5")

    def test_postgres_inner_limit_does_not_replace_outer_cap(self):
        out = mc.guard_free_select(
            "postgres",
            "SELECT * FROM claims c JOIN "
            "(SELECT id FROM other LIMIT 999999) o ON o.id = c.id",
            100)
        self.assertIn("LIMIT 100) o", out)
        self.assertTrue(out.endswith("LIMIT 100"), out)

    def test_postgres_limit_all_refused(self):
        with self.assertRaises(mc.McpRefused):
            mc.guard_free_select(
                "postgres", "SELECT id FROM claims LIMIT ALL", 100)

    def test_postgres_limit_expression_refused(self):
        with self.assertRaises(mc.McpRefused):
            mc.guard_free_select(
                "postgres", "SELECT id FROM claims LIMIT 100 + 999999", 100)

if __name__ == "__main__":
    unittest.main(verbosity=2)
