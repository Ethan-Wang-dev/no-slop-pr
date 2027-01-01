"""Unit tests for CLI subcommands, exit codes, JSON output, and safe `init`."""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import pathlib
import shlex
import stat
import sys
import tempfile
import unittest
from unittest import mock

from tests.helpers import TempGitRepo, make_receipt

from no_slop_pr import __version__
from no_slop_pr.cli import build_parser, main
from no_slop_pr.commands.init import load_bundled_skill_files, load_hook_template
from no_slop_pr.verify import REQUIRED_RECEIPT_FIELDS

EXPECTED_SKILL_FILES = (
    "SKILL.md",
    "references/author-antipatterns.md",
    "references/bug-discovery-and-triage.md",
    "references/external-issue-playbook.md",
    "references/feature-implementation-playbook.md",
    "references/feature-issue-sop.md",
    "references/maintainer-first-principles.md",
    "references/minimal-fix-and-tests.md",
    "references/review-and-pr-rubric.md",
)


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

    def test_init_skill_and_agent_safe_install(self) -> None:
        self.assertEqual(__version__, "0.6.0")
        loaded_pairs = load_bundled_skill_files()
        loaded = dict(loaded_pairs)
        self.assertEqual([rel for rel, _ in loaded_pairs], sorted(EXPECTED_SKILL_FILES))
        self.assertIn("name: no-slop-pr", loaded["SKILL.md"])

        with TempGitRepo() as repo:
            repo.write("README.md", "# Demo\n")
            repo.commit("chore: init")

            # Fresh install writes all 3 skill files without writing .no-slop-pr.yml
            code, out, err = _run_cli(["init", "--repo", repo.root, "--skill"])
            self.assertEqual(code, 0, err)
            skill_root = os.path.join(repo.root, ".agents", "skills", "no-slop-pr")
            self.assertFalse(os.path.exists(os.path.join(repo.root, ".no-slop-pr.yml")))
            for rel in EXPECTED_SKILL_FILES:
                self.assertTrue(os.path.isfile(os.path.join(skill_root, *rel.split("/"))))
            self.assertIn("SKILL.md", out)

            # Re-run without --force refuses overwrite
            code2, _, err2 = _run_cli(["init", "--repo", repo.root, "--skill"])
            self.assertEqual(code2, 1)
            self.assertIn("Refusing to overwrite", err2)

            # Broken symlink at SKILL.md must NOT be followed without --force
            skill_md = os.path.join(skill_root, "SKILL.md")
            os.unlink(skill_md)
            target_outside = os.path.join(repo.external_dir, "should_not_exist.md")
            os.symlink(target_outside, skill_md)
            code3, _, err3 = _run_cli(["init", "--repo", repo.root, "--skill"])
            self.assertEqual(code3, 1)
            self.assertIn("Refusing to overwrite", err3)
            self.assertFalse(os.path.exists(target_outside))

            # With --force, broken symlink is unlinked and replaced safely (target untouched!)
            code4, _, err4 = _run_cli(["init", "--repo", repo.root, "--skill", "--force"])
            self.assertEqual(code4, 0, err4)
            self.assertFalse(os.path.islink(skill_md))
            self.assertFalse(os.path.exists(target_outside))

            # Symlinked directory inside skill target is refused with exit 2
            refs_dir = os.path.join(skill_root, "references")
            for name in os.listdir(refs_dir):
                os.unlink(os.path.join(refs_dir, name))
            os.rmdir(refs_dir)
            os.symlink(repo.external_dir, refs_dir)
            code5, _, err5 = _run_cli(["init", "--repo", repo.root, "--skill", "--force"])
            self.assertEqual(code5, 2)
            self.assertIn("symlinked directory", err5)

            # Relative path escaping repo root and --skill-dir without --skill exit 2
            code6, _, err6 = _run_cli(["init", "--repo", repo.root, "--skill", "--skill-dir", "../escape"])
            self.assertEqual((code6, "escapes repository root" in err6), (2, True))
            code7, _, err7 = _run_cli(["init", "--repo", repo.root, "--skill-dir", "custom"])
            self.assertEqual((code7, "--skill-dir requires --skill" in err7), (2, True))

        # Absolute --skill-dir and --agent work even outside a git repository
        with tempfile.TemporaryDirectory() as non_git:
            abs_dir = os.path.join(non_git, "my-skill")
            code_abs, _, err_abs = _run_cli(["init", "--repo", non_git, "--skill", "--skill-dir", abs_dir])
            self.assertEqual(code_abs, 0, err_abs)
            self.assertTrue(os.path.isfile(os.path.join(abs_dir, "SKILL.md")))

            code_ag, out_ag, err_ag = _run_cli(["init", "--repo", non_git, "--agent"])
            self.assertEqual(code_ag, 0, err_ag)
            for token in ("no-slop-pr triage", "no-slop-pr check", "no-slop-pr review", "--mode maintainer"):
                self.assertIn(token, out_ag)
            self.assertFalse(os.path.exists(os.path.join(non_git, ".no-slop-pr.yml")))

            # Packaged wheel resource lookup (`_skill_data`, `_hook_data`) takes precedence and walks *.md dynamically
            fake_pkg = pathlib.Path(non_git) / "wheel_pkg"
            wheel_skill_files = (*EXPECTED_SKILL_FILES, "references/extra-guide.md")
            for rel in wheel_skill_files:
                target = fake_pkg / "_skill_data" / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(f"WHEEL:{rel}\n", encoding="utf-8")
            hook_target = fake_pkg / "_hook_data" / "pre-push.example"
            hook_target.parent.mkdir(parents=True, exist_ok=True)
            hook_target.write_text("#!/usr/bin/env sh\n# WHEEL HOOK\n", encoding="utf-8")
            with mock.patch("no_slop_pr.commands.init.resources.files", return_value=fake_pkg):
                pkg_loaded = dict(load_bundled_skill_files())
                pkg_hook = load_hook_template()
            self.assertEqual(pkg_loaded["SKILL.md"], "WHEEL:SKILL.md\n")
            self.assertEqual(pkg_loaded["references/extra-guide.md"], "WHEEL:references/extra-guide.md\n")
            self.assertEqual(len(pkg_loaded), len(wheel_skill_files))
            self.assertEqual(pkg_hook, "#!/usr/bin/env sh\n# WHEEL HOOK\n")

    def test_init_write_oserror_exits_2_without_traceback(self) -> None:
        real_open = open

        def fail_on_write(path: object, mode: str = "r", *args: object, **kwargs: object) -> object:
            if "w" in mode:
                raise PermissionError("read-only filesystem")
            return real_open(path, mode, *args, **kwargs)  # type: ignore[arg-type]

        with tempfile.TemporaryDirectory() as non_git:
            abs_dir = os.path.join(non_git, "ro-skill")
            with mock.patch("builtins.open", side_effect=fail_on_write):
                code, _, err = _run_cli(["init", "--repo", non_git, "--skill", "--skill-dir", abs_dir])
            self.assertEqual(code, 2)
            self.assertIn("Error: Unable to write", err)
            self.assertNotIn("Traceback", err)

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

    def test_check_tier_l1_l2_and_init_run_section(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/app.py", "x = 0\n")
            repo.commit("chore: base")

            # init writes .no-slop-pr.yml including the `run:` section
            code_init, _, err_init = _run_cli(["init", "--repo", repo.root])
            self.assertEqual(code_init, 0, err_init)
            with open(os.path.join(repo.root, ".no-slop-pr.yml"), encoding="utf-8") as fh:
                cfg_text = fh.read()
            self.assertIn("\nrun:\n", cfg_text)
            self.assertIn('  setup_cmd: ""\n', cfg_text)
            self.assertIn("  enforce: warn\n", cfg_text)
            repo.write(".no-slop-pr.yml", cfg_text.replace("  enforce: warn\n", "  enforce: block\n", 1))
            repo.commit("chore: add starter config")

            repo.checkout_new("fix/l2-change")
            repo.write("src/app.py", "x = 0\n" + "\n".join(f"v_{i} = {i}" for i in range(50)) + "\n")
            repo.commit("fix: 50 net prod lines")

            # Default (L1) and explicit --tier L1 reject 50 net prod lines
            for extra in ([], ["--tier", "L1"]):
                code_l1, out_l1, err_l1 = _run_cli(["check", "--repo", repo.root, "--profile", "oss-pr", *extra, "--json"])
                self.assertEqual(code_l1, 1, err_l1)
                codes = {f["code"] for f in json.loads(out_l1)["findings"] if f["severity"] == "error"}
                self.assertIn("PROD_NET_BUDGET_EXCEEDED", codes)

            # --tier L2 raises cap to 70 net / 110 added -> PASS
            code_l2, out_l2, err_l2 = _run_cli(["check", "--repo", repo.root, "--profile", "oss-pr", "--tier", "L2", "--json"])
            self.assertEqual(code_l2, 0, out_l2 + err_l2)
            self.assertEqual(json.loads(out_l2)["verdict"], "PASS")

            # Doc changes remain blocked under --tier L2
            repo.write("README.md", "# Unrequested doc edit\n")
            repo.commit("docs: unrequested")
            code_doc, out_doc, _ = _run_cli(["check", "--repo", repo.root, "--profile", "oss-pr", "--tier", "L2", "--json"])
            self.assertEqual(code_doc, 1)
            doc_codes = {f["code"] for f in json.loads(out_doc)["findings"] if f["severity"] == "error"}
            self.assertIn("UNALLOWED_DOC_CHANGES", doc_codes)

            # Exceeding 70 net lines still fails under --tier L2
            repo.git("reset", "--hard", "HEAD~1")
            repo.write("src/app.py", "x = 0\n" + "\n".join(f"v_{i} = {i}" for i in range(75)) + "\n")
            repo.commit("fix: 75 net prod lines")
            code_over, out_over, _ = _run_cli(["check", "--repo", repo.root, "--profile", "oss-pr", "--tier", "L2", "--json"])
            self.assertEqual(code_over, 1)
            over_codes = {f["code"] for f in json.loads(out_over)["findings"] if f["severity"] == "error"}
            self.assertIn("PROD_NET_BUDGET_EXCEEDED", over_codes)

            # Stricter base-branch cap (max_prod_net_lines: 20) stays locked under --tier L2
            repo.git("checkout", "main")
            repo.write(".no-slop-pr.yml", "profile: oss-pr\nbudget:\n  max_prod_net_lines: 20\n")
            repo.commit("chore: tighten prod cap to 20")
            repo.checkout_new("fix/strict-l2")
            repo.write("src/app.py", "x = 0\n" + "\n".join(f"v_{i} = {i}" for i in range(30)) + "\n")
            repo.commit("fix: 30 net prod lines")
            code_st, out_st, _ = _run_cli(["check", "--repo", repo.root, "--tier", "L2", "--json"])
            self.assertEqual(code_st, 1)
            st_codes = {f["code"] for f in json.loads(out_st)["findings"] if f["severity"] == "error"}
            self.assertIn("PROD_NET_BUDGET_EXCEEDED", st_codes)

    def test_verify_omitted_checks_warnings_and_flags(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/app.py", "def f(): return 1\n")
            repo.write(
                "tests/test_app.py",
                "import unittest\nfrom src.app import f\n"
                "class T(unittest.TestCase):\n    def test_f(self):\n        self.assertGreater(f(), 0)\n",
            )
            repo.commit("chore: init")
            repo.checkout_new("fix/verify-cli")
            repo.write("src/app.py", "def f(): return 2\n")
            repo.write(
                "tests/test_app.py",
                "import unittest\nfrom src.app import f\n"
                "class T(unittest.TestCase):\n    def test_f(self):\n        self.assertGreaterEqual(f(), 1)\n",
            )
            sha = repo.commit("fix: bump return value")
            fresh = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
            rcpt = repo.write_receipt(make_receipt(sha, checked_at=fresh), "ok.json")

            # Omitting --ai-used and --verify-repro warns visibly and marks not_checked (never silent not_required)
            code, out, err = _run_cli(["verify", "--repo", repo.root, "--receipt", rcpt, "--json"])
            self.assertEqual(code, 0, err)
            data = json.loads(out)
            codes = {f["code"] for f in data["findings"] if f["severity"] == "warning"}
            self.assertLessEqual({"AI_POLICY_NOT_CHECKED", "REPRO_VERIFY_NOT_RUN"}, codes)
            self.assertGreaterEqual(data["warning_count"], 2)
            self.assertEqual(data["ai_policy"]["disclosure_status"], "not_checked")

            # Human output prints both warnings under WARNINGS:
            hcode, hout, herr = _run_cli(["verify", "--repo", repo.root, "--receipt", rcpt])
            self.assertEqual(hcode, 0, herr)
            self.assertIn("WARNINGS:", hout)
            self.assertIn("AI_POLICY_NOT_CHECKED", hout)
            self.assertIn("REPRO_VERIFY_NOT_RUN", hout)

            # Explicit --ai-used no clears AI_POLICY_NOT_CHECKED and keeps disclosure_status='not_required'
            code_no, out_no, err_no = _run_cli(
                ["verify", "--repo", repo.root, "--receipt", rcpt, "--ai-used", "no", "--json"]
            )
            self.assertEqual(code_no, 0, err_no)
            data_no = json.loads(out_no)
            no_codes = {f["code"] for f in data_no["findings"]}
            self.assertNotIn("AI_POLICY_NOT_CHECKED", no_codes)
            self.assertIn("REPRO_VERIFY_NOT_RUN", no_codes)
            self.assertIs(data_no["ai_policy"]["ai_used"], False)
            self.assertEqual(data_no["ai_policy"]["disclosure_status"], "not_required")

            # Explicit --verify-repro runs repro check, clears REPRO_VERIFY_NOT_RUN, and blocks on REPRO_NOT_SENSITIVE
            test_cmd = f"{shlex.quote(sys.executable)} -m unittest discover -s tests -p test_app.py"
            code_rep, out_rep, err_rep = _run_cli(
                [
                    "verify", "--repo", repo.root, "--receipt", rcpt,
                    "--ai-used", "no", "--verify-repro", "--kind", "fix",
                    "--repro-test-cmd", test_cmd, "--json",
                ]
            )
            self.assertEqual(code_rep, 1, err_rep)
            data_rep = json.loads(out_rep)
            rep_codes = {f["code"] for f in data_rep["findings"]}
            self.assertNotIn("AI_POLICY_NOT_CHECKED", rep_codes)
            self.assertNotIn("REPRO_VERIFY_NOT_RUN", rep_codes)
            self.assertIn("REPRO_NOT_SENSITIVE", rep_codes)

            # FIX_FIRST blocks with VERDICT_FIX (not INVALID_VERDICT)
            ff_rcpt = repo.write_receipt(make_receipt(sha, verdict="FIX_FIRST", checked_at=fresh), "ff.json")
            code_ff, out_ff, _ = _run_cli(["verify", "--repo", repo.root, "--receipt", ff_rcpt, "--ai-used", "no", "--json"])
            self.assertEqual(code_ff, 1)
            ff_codes = {f["code"] for f in json.loads(out_ff)["findings"] if f["severity"] == "error"}
            self.assertIn("VERDICT_FIX", ff_codes)
            self.assertNotIn("INVALID_VERDICT", ff_codes)

            # --template emits all optional v0.6 fields with valid defaults
            code_tpl, out_tpl, err_tpl = _run_cli(["verify", "--template"])
            self.assertEqual(code_tpl, 0, err_tpl)
            tpl = json.loads(out_tpl)
            self.assertLessEqual(
                {
                    "session_ids", "stage_timestamps", "live_dup_conflicts",
                    "effective_max", "calibrated_reason", "audit_flags",
                    "invariant_ledger", "reverse_edges_checked",
                },
                set(tpl),
            )
            tpl["head_sha"] = sha
            tpl["checked_at"] = fresh
            tpl["stage_timestamps"] = dict.fromkeys(tpl["stage_timestamps"], fresh)
            tpl_rcpt = repo.write_receipt(tpl, "tpl.json")
            code_tr, out_tr, err_tr = _run_cli(
                ["verify", "--repo", repo.root, "--receipt", tpl_rcpt, "--skip-check", "--ai-used", "no", "--json"]
            )
            self.assertEqual(code_tr, 0, err_tr)
            tr_codes = {f["code"] for f in json.loads(out_tr)["findings"]}
            self.assertNotIn("AI_POLICY_NOT_CHECKED", tr_codes)
            self.assertIn("REPRO_VERIFY_NOT_RUN", tr_codes)


if __name__ == "__main__":
    unittest.main()
