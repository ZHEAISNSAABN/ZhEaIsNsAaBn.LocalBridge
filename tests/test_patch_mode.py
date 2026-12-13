#!/usr/bin/env python3
"""Patch-mode tests for localbridge_git_lite (unittest, no pytest needed)."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import localbridge_git_lite as lb  # noqa: E402

SECRET_VALUE = "supersecretvalue123"


def git(repo: Path, *args: str) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


class PatchModeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        (self.repo / "src").mkdir()
        (self.repo / "src" / "a.txt").write_text("alpha\nbeta\n")
        (self.repo / "appsettings.json").write_text(
            '{"ConnectionStrings": {"Db": "Server=x;Password=' + SECRET_VALUE + '"}}\n')
        (self.repo / ".env").write_text("TOKEN=" + SECRET_VALUE + "\n")
        (self.repo / "notes.txt").write_text("password=" + SECRET_VALUE + "\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "root commit")
        self.root_commit = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "src" / "a.txt").write_text("alpha\nbeta\ngamma\n")
        (self.repo / "src" / "b.txt").write_text("new file\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "second commit")
        self.bridge = lb.GitBridge({"r": self.repo}, set(), True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_show_patch_returns_lines(self):
        out = self.bridge.show("r", "HEAD", "patch")
        self.assertIn("+gamma", out["patch"])
        self.assertIn("+new file", out["patch"])
        self.assertFalse(out["truncated"])
        self.assertGreater(out["patchBytes"], 0)

    def test_show_patch_root_commit(self):
        out = self.bridge.show("r", self.root_commit, "patch")
        self.assertIn("+alpha", out["patch"])

    def test_show_patch_secret_files_never_leak(self):
        out = self.bridge.show("r", self.root_commit, "patch")
        self.assertNotIn(SECRET_VALUE, out["patch"])
        self.assertIn("appsettings.json", out["excludedSecretFiles"])
        self.assertIn(".env", out["excludedSecretFiles"])
        # notes.txt is not a secret path but its content is secret-looking.
        self.assertIn("notes.txt", out["deniedContentFiles"])

    def test_show_patch_path_filter(self):
        out = self.bridge.show("r", "HEAD", "patch", "src/a.txt")
        self.assertIn("+gamma", out["patch"])
        self.assertNotIn("new file", out["patch"])
        self.assertEqual([f["path"] for f in out["files"]], ["src/a.txt"])
        out_dir = self.bridge.show("r", "HEAD", "patch", "src")
        self.assertIn("+new file", out_dir["patch"])

    def test_show_stat_and_name_still_work(self):
        stat = self.bridge.show("r", "HEAD", "stat")
        self.assertIn("a.txt", stat["stat"])
        name = self.bridge.show("r", "HEAD", "name")
        self.assertEqual(name["fileCount"], 2)

    def test_bad_rev_and_mode_rejected(self):
        for rev in ["-x", "--upload-pack=touch", "HEAD..HEAD", "no-such-ref-xyz"]:
            with self.assertRaises(lb.BridgeError) as ctx:
                self.bridge.show("r", rev, "patch")
            self.assertEqual(ctx.exception.reason, "bad_rev", rev)
        with self.assertRaises(lb.BridgeError) as ctx:
            self.bridge.show("r", "HEAD", "bogus")
        self.assertEqual(ctx.exception.reason, "bad_mode")

    def test_secret_or_escaping_path_filter_rejected(self):
        with self.assertRaises(lb.BridgeError) as ctx:
            self.bridge.show("r", "HEAD", "patch", "appsettings.json")
        self.assertEqual(ctx.exception.reason, "denied_path")
        for bad in ["../outside", ":(exclude)src", "/etc/passwd".lstrip("/") + "/.."]:
            with self.assertRaises(lb.BridgeError):
                self.bridge.show("r", "HEAD", "patch", bad)

    def test_oversize_patch_truncates_with_flag(self):
        (self.repo / "big.txt").write_text("x" * 200 + "\n" * 1 + "".join(
            f"line {i} {'y' * 100}\n" for i in range(2000)))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "big")
        out = self.bridge.show("r", "HEAD", "patch")
        self.assertTrue(out["truncated"])
        self.assertLessEqual(out["patchBytes"], lb.DIFF_MAX_BYTES)

    def test_diff_patch_worktree_and_staged(self):
        (self.repo / "src" / "a.txt").write_text("alpha\nbeta\ngamma\ndelta\n")
        (self.repo / ".env").write_text("TOKEN=changed" + SECRET_VALUE + "\n")
        out = self.bridge.diff("r", "patch", "worktree")
        section = out["sections"]["worktree"]
        self.assertIn("+delta", section["patch"])
        self.assertNotIn(SECRET_VALUE, section["patch"])
        self.assertIn(".env", section["excludedSecretFiles"])
        git(self.repo, "add", "src/a.txt", ".env")
        out = self.bridge.diff("r", "patch", "staged")
        section = out["sections"]["staged"]
        self.assertIn("+delta", section["patch"])
        self.assertNotIn(SECRET_VALUE, section["patch"])

    def test_diff_full_alias_and_path_filter(self):
        (self.repo / "src" / "a.txt").write_text("alpha\nbeta\ngamma\ndelta\n")
        (self.repo / "src" / "b.txt").write_text("changed\n")
        out = self.bridge.diff("r", "full", "worktree", "src/b.txt")
        patch = out["sections"]["worktree"]["patch"]
        self.assertIn("+changed", patch)
        self.assertNotIn("+delta", patch)


if __name__ == "__main__":
    unittest.main(verbosity=2)
