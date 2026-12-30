"""Unit tests for CLI subcommands, exit codes, JSON output, and safe `init`."""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import stat
import tempfile
import unittest

from tests.helpers import TempGitRepo, make_receipt

from no_slop_pr.cli import build_parser, main
from no_slop_pr.verify import REQUIRED_RECEIPT_FIELDS


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


class TestCLI(unittest.TestCase):
    def test_verify_template(self) -> None:
        code, out, err = _run_cli(["verify", "--template"])
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertTrue(REQUIRED_RECEIPT_FIELDS.issubset(data.keys()))

    def test_review_flag_defaults_and_aliases(self) -> None:
        args = build_parser().parse_args(["review"])
        self.assertEqual((args.timeout, args.pr_body, args.issue_url, args.issue_author, args.allow_unspecified_author), (360, None, None, None, False))
        self.assertEqual(build_parser().parse_args(["review", "--draft", "pr.md"]).pr_body, "pr.md")
        code, out, _ = _run_cli(["review", "--help"])
        self.assertEqual(code, 0)
        self.assertIn("default: 360", " ".join(out.split()))

    def test_init_safe_overwrite_and_broken_symlink_guard(self) -> None:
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

            # Broken symlink at hook_path must NOT be followed without --force
            os.unlink(hook_path)
            target_outside = os.path.join(repo.external_dir, "should_not_be_created")
            os.symlink(target_outside, hook_path)

            code2, _, err2 = _run_cli(["init", "--repo", repo.root, "--hook-only"])
            self.assertEqual(code2, 1)
            self.assertIn("Refusing to overwrite", err2)
            self.assertFalse(os.path.exists(target_outside))

            # With --force, symlink is unlinked and replaced safely (target_outside untouched!)
            code3, _, err3 = _run_cli(["init", "--repo", repo.root, "--hook-only", "--force"])
            self.assertEqual(code3, 0, err3)
            self.assertFalse(os.path.islink(hook_path))
            self.assertFalse(os.path.exists(target_outside))

    def test_check_and_verify_exit_codes_json_and_missing_draft(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/app.py", "def f(): return 1\n")
            repo.commit("chore: init")
            repo.checkout_new("fix/small")
            repo.write("src/app.py", "def f(): return 2\n")
            sha = repo.commit("fix: return 2")

            code, out, err = _run_cli(["check", "--repo", repo.root, "--json"])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["verdict"], "PASS")

            # Missing draft file returns exit 2 consistently for both check and verify
            code_md, _, err_md = _run_cli(["check", "--repo", repo.root, "--draft", "/nonexistent/draft.md"])
            self.assertEqual(code_md, 2)
            self.assertIn("Draft file not found", err_md)

            fresh = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
            ship_rcpt = repo.write_receipt(make_receipt(sha, checked_at=fresh), "ship.json")
            code_vmd, _, err_vmd = _run_cli(["verify", "--repo", repo.root, "--receipt", ship_rcpt, "--draft", "/nonexistent/draft.md"])
            self.assertEqual(code_vmd, 2)
            self.assertIn("Draft file not found", err_vmd)

            # Valid verify -> exit 0
            code_ok, out_ok, err_ok = _run_cli(["verify", "--repo", repo.root, "--receipt", ship_rcpt, "--json"])
            self.assertEqual(code_ok, 0, err_ok)
            self.assertEqual(json.loads(out_ok)["verdict"], "PASS")

            # Missing --receipt -> exit 2; DROP -> exit 1
            self.assertEqual(_run_cli(["verify", "--repo", repo.root])[0], 2)
            drop_rcpt = repo.write_receipt(make_receipt(sha, verdict="DROP", checked_at=fresh), "drop.json")
            self.assertEqual(_run_cli(["verify", "--repo", repo.root, "--receipt", drop_rcpt, "--json"])[0], 1)

            # Bad base or head ref -> exit 2 (clean stderr, no traceback)
            self.assertEqual(_run_cli(["check", "--repo", repo.root, "--base", "no-such-ref"])[0], 2)
            for bad_head in ("no-such-head", "", "--bad-flag"):
                code_bh, _, err_bh = _run_cli(["check", "--repo", repo.root, f"--head={bad_head}"])
                self.assertEqual(code_bh, 2)
                self.assertIn("Head ref not found", err_bh)
                self.assertNotIn("Traceback", err_bh)

            # Historical --head succeeds even when worktree is dirty
            base_sha = repo.git("rev-parse", "main")
            repo.write("src/app.py", "def f(): return 999\n")  # dirty worktree
            code_hist, out_hist, err_hist = _run_cli(
                ["check", "--repo", repo.root, "--base", base_sha, "--head", sha, "--json"]
            )
            self.assertEqual(code_hist, 0, err_hist)
            payload = json.loads(out_hist)
            self.assertEqual(payload["verdict"], "PASS")
            self.assertEqual(payload["head_sha"], sha)

        with tempfile.TemporaryDirectory() as non_git:
            self.assertEqual(_run_cli(["check", "--repo", non_git])[0], 2)


if __name__ == "__main__":
    unittest.main()
