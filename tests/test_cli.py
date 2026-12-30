"""Unit tests for CLI subcommands, exit codes, JSON output, and safe `init`."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import tempfile
import unittest

from tests.helpers import TempGitRepo, make_receipt

from no_slop_pr.cli import main
from no_slop_pr.verify import REQUIRED_RECEIPT_FIELDS


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


class TestCLI(unittest.TestCase):
    def test_template_and_verify_template(self) -> None:
        for cmd in (["template"], ["verify", "--template"]):
            with self.subTest(cmd=cmd):
                code, out, err = _run_cli(cmd)
                self.assertEqual(code, 0, err)
                data = json.loads(out)
                self.assertTrue(REQUIRED_RECEIPT_FIELDS.issubset(data.keys()))

    def test_init_writes_config_and_hook_and_refuses_overwrite_without_force(self) -> None:
        with TempGitRepo() as repo:
            repo.write("README.md", "# Demo\n")
            repo.commit("chore: init")

            code, out, err = _run_cli(["init", "--repo", repo.root, "--hook"])
            self.assertEqual(code, 0, err)
            cfg_path = os.path.join(repo.root, ".no-slop-pr.yml")
            hook_path = os.path.join(repo.root, ".git", "hooks", "pre-push")
            self.assertTrue(os.path.isfile(cfg_path))
            self.assertTrue(os.path.isfile(hook_path))
            self.assertTrue(os.stat(hook_path).st_mode & stat.S_IXUSR)
            self.assertIn(".no-slop-pr.yml", out)

            # Custom marker in existing hook must NOT be clobbered without --force
            with open(hook_path, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\necho custom-hook\n")

            code2, _, err2 = _run_cli(["init", "--repo", repo.root, "--hook-only"])
            self.assertEqual(code2, 1)
            self.assertIn("Refusing to overwrite", err2)
            with open(hook_path, "r", encoding="utf-8") as fh:
                self.assertIn("custom-hook", fh.read())

            # With --force, overwrite succeeds
            code3, _, err3 = _run_cli(
                ["init", "--repo", repo.root, "--hook-only", "--force"]
            )
            self.assertEqual(code3, 0, err3)
            with open(hook_path, "r", encoding="utf-8") as fh:
                self.assertIn("no-slop-pr check", fh.read())

    def test_check_exit_codes_and_json_schema(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/app.py", "def f():\n    return 1\n")
            repo.commit("chore: init")
            repo.checkout_new("fix/small")
            repo.write("src/app.py", "def f():\n    return 2\n")
            repo.commit("fix: return 2")

            code, out, err = _run_cli(["check", "--repo", repo.root, "--json"])
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertEqual(payload["verdict"], "PASS")
            self.assertEqual(payload["error_count"], 0)
            self.assertIn("metrics", payload)
            self.assertEqual(payload["metrics"]["prod_files"], 1)

            # Now violate doc rule -> exit 1
            repo.write("README.md", "# Unrequested doc edit\n")
            repo.commit("docs: touch readme")
            code_fail, out_fail, _ = _run_cli(["check", "--repo", repo.root, "--json"])
            self.assertEqual(code_fail, 1)
            payload_fail = json.loads(out_fail)
            self.assertEqual(payload_fail["verdict"], "FAIL")
            self.assertGreaterEqual(payload_fail["error_count"], 1)

            # Bad base ref -> exit 2
            code_err, _, err_msg = _run_cli(
                ["check", "--repo", repo.root, "--base", "does-not-exist"]
            )
            self.assertEqual(code_err, 2)
            self.assertIn("Base ref not found", err_msg)

        # Non-git directory -> exit 2
        with tempfile.TemporaryDirectory() as non_git:
            code_ng, _, err_ng = _run_cli(["check", "--repo", non_git])
            self.assertEqual(code_ng, 2)
            self.assertIn("Not a git repository", err_ng)

    def test_verify_exit_codes_and_missing_receipt_usage_error(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/app.py", "def f():\n    return 1\n")
            repo.commit("chore: init")
            repo.checkout_new("fix/small")
            repo.write("src/app.py", "def f():\n    return 2\n")
            sha = repo.commit("fix: return 2")

            # Missing --receipt -> exit 2
            code_usage, _, err_usage = _run_cli(["verify", "--repo", repo.root])
            self.assertEqual(code_usage, 2)
            self.assertIn("--receipt", err_usage)

            # Receipt with DROP verdict -> exit 1
            import datetime

            fresh_ts = (
                datetime.datetime.now(datetime.timezone.utc)
                - datetime.timedelta(minutes=5)
            ).isoformat().replace("+00:00", "Z")
            drop_rcpt = repo.write_receipt(
                make_receipt(sha, verdict="DROP", checked_at=fresh_ts), "drop.json"
            )
            code_drop, out_drop, _ = _run_cli(
                ["verify", "--repo", repo.root, "--receipt", drop_rcpt, "--json"]
            )
            self.assertEqual(code_drop, 1)
            self.assertEqual(json.loads(out_drop)["verdict"], "FAIL")

            # Valid fresh SHIP receipt -> exit 0
            ship_rcpt = repo.write_receipt(
                make_receipt(sha, verdict="SHIP", checked_at=fresh_ts), "ship.json"
            )
            code_ok, out_ok, err_ok = _run_cli(
                ["verify", "--repo", repo.root, "--receipt", ship_rcpt, "--json"]
            )
            self.assertEqual(code_ok, 0, err_ok)
            self.assertEqual(json.loads(out_ok)["verdict"], "PASS")


if __name__ == "__main__":
    unittest.main()
