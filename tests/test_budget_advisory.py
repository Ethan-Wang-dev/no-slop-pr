"""Unit and CLI tests for F3: advisory default line budgets, provenance, exemption, and pure renames."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import re
import subprocess
from typing import Any
import unittest

from tests.helpers import FIXED_NOW, TempGitRepo, make_receipt

from no_slop_pr.checks import engine, is_generated
from no_slop_pr.cli import main
from no_slop_pr.config import profile_defaults
from no_slop_pr.formatting import format_result_human
from no_slop_pr.models import BudgetReport, CheckResult, DiffMetrics, LineStat
from no_slop_pr.verify import verify_receipt

JSON_ARGS = ("--json",)
BANNED_WORDS = re.compile(r"\b(safe|mechanical)\b", re.IGNORECASE)

OSS = "profile: oss-pr\n"
BLOCK = OSS + "budget:\n  enforce: block\n"
NET_35 = OSS + "budget:\n  max_prod_net_lines: 35\n"

# Built by concatenation so this file does not trip the scanners it exercises.
FAKE_SECRET = "sk-" + "ant-" + "A" * 24
FAKE_LOCAL_PATH = "/Users" + "/jdoe/work/app"
FAKE_AI_TRAILER = "Co-Authored-" + "By: ExampleClaude <noreply@" + "anthropic.com>"

TEST_BASE = "def test_base():\n    assert abs(-1) == 1\n"


def lines(prefix: str, count: int) -> str:
    return "".join(f"{prefix}_{i} = {i}\n" for i in range(count))


APP_BASE = lines("BASE", 40)


def _sev_name(severity: str) -> str:
    return {"errors": "error", "warnings": "warning", "notices": "notice"}[severity]


def codes(payload: dict[str, Any], severity: str) -> list[str]:
    target = _sev_name(severity)
    return [f["code"] for f in payload["findings"] if f["severity"] == target]


def all_codes(payload: dict[str, Any]) -> list[str]:
    return [f["code"] for f in payload["findings"]]


def message(payload: dict[str, Any], severity: str, code: str) -> str:
    target = _sev_name(severity)
    return next(f["message"] for f in payload["findings"] if f["severity"] == target and f["code"] == code)


class BudgetRepoCase(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = TempGitRepo()
        self.addCleanup(self.repo.__exit__, None, None, None)
        self.base = ""

    def start(self, config: str | None = None, files: dict[str, str] | None = None) -> None:
        """Commit the base state (config included) and branch off it."""
        if config is not None:
            self.repo.write(".no-slop-pr.yml", config)
        base_files = {"src/app.py": APP_BASE, "tests/test_app.py": TEST_BASE, **(files or {})}
        for rel, text in base_files.items():
            self.repo.write(rel, text)
        self.repo.commit("chore: base")
        self.base = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=self.repo.root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.repo.checkout_new("feat/budget")

    def add_prod(self, count: int) -> None:
        self.repo.write("src/app.py", APP_BASE + lines("NEW", count))

    def run_cli(self, *extra: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        cwd = os.getcwd()
        os.chdir(self.repo.root)
        try:
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(["check", "--base", self.base, *extra])
        finally:
            os.chdir(cwd)
        return rc, out.getvalue(), err.getvalue()

    def check_json(self, *extra: str) -> tuple[int, dict[str, Any]]:
        rc, out, err = self.run_cli(*JSON_ARGS, *extra)
        self.assertTrue(out.strip(), f"no JSON on stdout; stderr: {err}")
        return rc, json.loads(out)

    def assert_wording(self, *extra: str) -> None:
        for mode in ((), JSON_ARGS):
            with self.subTest(mode=mode or "human"):
                _, out, err = self.run_cli(*mode, *extra)
                self.assertIsNone(BANNED_WORDS.search(out + err))


class IsGeneratedTests(unittest.TestCase):
    def test_generated_paths(self) -> None:
        for path in (
            "x_pb2.py",
            "src/proto/a_pb2_grpc.py",
            "msg.pb.go",
            "msg.pb.cc",
            "msg.pb.h",
            "msg.pb.ts",
            "msg.pb.js",
            "src/foo.generated.ts",
            "bar.gen.py",
            "lib/m.g.dart",
            "lib/m.freezed.dart",
            "Form.designer.cs",
            "Form.Designer.cs",
            "Model.g.cs",
            "app.min.js",
            "style.min.css",
            "dist/app.bundle.js",
        ):
            with self.subTest(path=path):
                self.assertTrue(is_generated(path))

    def test_regular_paths(self) -> None:
        for path in (
            "src/generator.py",
            "src/generic.py",
            "src/gen_utils.py",
            "gen_helper.py",
            "src/minimal.js",
            "app.py",
            "src/generated.py",
            "src/foo.gen.d/app.py",
            "src/bundle.js",
            "src/designer.cs",
            "src/pb2.py",
        ):
            with self.subTest(path=path):
                self.assertFalse(is_generated(path))


class NormalizeBudgetExemptTests(unittest.TestCase):
    def test_none_passes_through(self) -> None:
        self.assertIsNone(engine.normalize_budget_exempt(None))

    def test_line_breaks_and_tabs_become_single_spaces(self) -> None:
        self.assertEqual(engine.normalize_budget_exempt("  vendor\r\n\tsync  now "), "vendor sync now")

    def test_control_characters_are_removed(self) -> None:
        self.assertEqual(engine.normalize_budget_exempt("ven\x00dor\x1b \x7fsync\x9f"), "vendor sync")

    def test_capped_at_200_characters(self) -> None:
        self.assertEqual(engine.normalize_budget_exempt("x" * 300), "x" * 200)

    def test_truncation_leaves_no_trailing_space(self) -> None:
        self.assertEqual(engine.normalize_budget_exempt("a" * 199 + " " + "b" * 10), "a" * 199)

    def test_empty_after_normalization_is_rejected(self) -> None:
        for reason in ("", "   ", "\t\n", "\x00\x1b"):
            with self.subTest(reason=reason), self.assertRaises(engine.ConfigError):
                engine.normalize_budget_exempt(reason)


class AdvisoryDefaultTests(BudgetRepoCase):
    def test_val_030_default_caps_are_advisory(self) -> None:
        self.start()
        self.add_prod(100)
        self.repo.commit("feat: grow app")

        rc, payload = self.check_json()

        self.assertEqual(rc, 0)
        self.assertEqual(codes(payload, "errors"), [])
        self.assertIn("PROD_NET_BUDGET_EXCEEDED", codes(payload, "warnings"))
        self.assertIn("PROD_ADDED_BUDGET_EXCEEDED", codes(payload, "warnings"))
        self.assertEqual(codes(payload, "notices").count("BUDGET_ADVISORY_DEFAULT"), 1)
        self.assertIn("budget.enforce: block", message(payload, "notices", "BUDGET_ADVISORY_DEFAULT"))
        self.assertNotIn("SLICE_SUGGESTED", all_codes(payload))
        self.assert_wording()

        rc, out, _ = self.run_cli()
        self.assertEqual(rc, 0)
        self.assertIn("budget.enforce: block", out)

    def test_within_caps_emits_no_budget_findings(self) -> None:
        self.start()
        self.add_prod(5)
        self.repo.commit("feat: small change")

        rc, payload = self.check_json()

        self.assertEqual(rc, 0)
        self.assertFalse([c for c in all_codes(payload) if "BUDGET" in c])

    def test_val_032_explicit_warn_has_no_default_notice(self) -> None:
        self.start(NET_35 + "  enforce: warn\n")
        self.add_prod(100)
        self.repo.commit("feat: grow app")

        rc, payload = self.check_json()

        self.assertEqual(rc, 0)
        self.assertIn("PROD_NET_BUDGET_EXCEEDED", codes(payload, "warnings"))
        self.assertNotIn("BUDGET_ADVISORY_DEFAULT", all_codes(payload))


class BlockingBudgetTests(BudgetRepoCase):
    def test_val_031_only_the_explicit_cap_blocks(self) -> None:
        self.start(NET_35)
        kept = "".join(APP_BASE.splitlines(keepends=True)[30:])
        self.repo.write("src/app.py", lines("NEW", 70) + kept)
        self.repo.commit("feat: rework app")

        rc, payload = self.check_json()

        self.assertEqual(rc, 1)
        self.assertEqual(payload["budget"]["prod"], {"files": 1, "added": 70, "deleted": 30, "net": 40})
        self.assertIn("PROD_NET_BUDGET_EXCEEDED", codes(payload, "errors"))
        self.assertNotIn("PROD_ADDED_BUDGET_EXCEEDED", codes(payload, "errors"))
        self.assertIn("PROD_ADDED_BUDGET_EXCEEDED", codes(payload, "warnings"))
        self.assertIn("BUDGET_ADVISORY_DEFAULT", codes(payload, "notices"))

    def test_trap_3_tier_l2_lifts_explicit_cap(self) -> None:
        self.start(NET_35)
        self.add_prod(50)
        self.repo.commit("feat: medium change")

        rc, payload = self.check_json("--tier", "L2")

        self.assertEqual(rc, 0)
        self.assertNotIn("PROD_NET_BUDGET_EXCEEDED", all_codes(payload))

    def test_trap_3_tier_l2_cap_still_blocks(self) -> None:
        self.start(NET_35)
        self.add_prod(75)
        self.repo.commit("feat: larger change")

        rc, payload = self.check_json("--tier", "L2")

        self.assertEqual(rc, 1)
        self.assertIn("PROD_NET_BUDGET_EXCEEDED", codes(payload, "errors"))

    def test_trap_4_null_cap_is_disabled(self) -> None:
        self.start(OSS + "budget:\n  max_prod_net_lines: null\n")
        self.add_prod(200)
        self.repo.commit("feat: grow app")

        _, payload = self.check_json()

        self.assertNotIn("PROD_NET_BUDGET_EXCEEDED", all_codes(payload))

    def test_internal_dev_keeps_slice_suggested(self) -> None:
        self.start("profile: internal-dev\nbudget:\n  warn_prod_net_lines: 10\n")
        self.add_prod(50)
        self.repo.commit("feat: grow app")

        _, payload = self.check_json()

        self.assertIn("SLICE_SUGGESTED", codes(payload, "warnings"))
        self.assertIn("prod net +50 > 10", message(payload, "warnings", "SLICE_SUGGESTED"))


class BudgetExemptTests(BudgetRepoCase):
    def start_oversized(self) -> None:
        self.start(BLOCK)
        self.add_prod(100)
        self.repo.commit("feat: vendor sync")

    def test_val_033_enforce_block_fails(self) -> None:
        self.start_oversized()

        rc, payload = self.check_json()

        self.assertEqual(rc, 1)
        self.assertIn("PROD_NET_BUDGET_EXCEEDED", codes(payload, "errors"))
        self.assertIsNone(payload["budget"]["exempt_reason"])
        self.assertFalse(payload["budget"]["exempt_applied"])

    def test_val_033_exemption_downgrades_to_warning(self) -> None:
        self.start_oversized()

        rc, payload = self.check_json("--budget-exempt", "vendor sync")

        self.assertEqual(rc, 0)
        self.assertEqual(codes(payload, "errors"), [])
        self.assertIn("PROD_NET_BUDGET_EXCEEDED", codes(payload, "warnings"))
        self.assertEqual(payload["budget"]["exempt_reason"], "vendor sync")
        self.assertTrue(payload["budget"]["exempt_applied"])
        self.assertIn("vendor sync", message(payload, "notices", "BUDGET_EXEMPTED"))
        self.assertNotIn("BUDGET_ADVISORY_DEFAULT", all_codes(payload))
        self.assert_wording("--budget-exempt", "vendor sync")

        rc, out, _ = self.run_cli("--budget-exempt", "vendor sync")
        self.assertEqual(rc, 0)
        self.assertIn("BUDGET_EXEMPTED", out)
        self.assertIn("exempt: vendor sync (applied)", out)

    def test_val_033_reason_is_normalized(self) -> None:
        self.start_oversized()
        raw = "vendor\r\nsync\x00\x1b " + "x" * 300

        rc, payload = self.check_json("--budget-exempt", raw)

        self.assertEqual(rc, 0)
        reason = payload["budget"]["exempt_reason"]
        self.assertTrue(reason.startswith("vendor sync x"))
        self.assertEqual(len(reason), 200)
        self.assertTrue(reason.isprintable())

    def test_val_033_blank_reason_exits_2(self) -> None:
        self.start_oversized()
        for reason in ("   ", "\t\n"):
            with self.subTest(reason=reason):
                rc, _, _ = self.run_cli("--budget-exempt", reason)
                self.assertEqual(rc, 2)

    def test_unneeded_exemption_is_reported_as_such(self) -> None:
        self.start(BLOCK)
        self.add_prod(5)
        self.repo.commit("feat: small change")

        rc, payload = self.check_json("--budget-exempt", "vendor sync")

        self.assertEqual(rc, 0)
        self.assertEqual(payload["budget"]["exempt_reason"], "vendor sync")
        self.assertFalse(payload["budget"]["exempt_applied"])
        self.assertNotIn("BUDGET_EXEMPTED", all_codes(payload))
        _, out, _ = self.run_cli("--budget-exempt", "vendor sync")
        self.assertIn("exempt: vendor sync (not needed)", out)


class ExemptionScopeTests(BudgetRepoCase):
    """VAL-034: the exemption covers line budgets and nothing else."""

    def assert_still_blocks(
        self,
        code: str,
        *,
        extra_config: str = "",
        files: dict[str, str | bytes] | None = None,
        commit_message: str = "feat: vendor sync",
    ) -> None:
        self.start(BLOCK + extra_config)
        self.add_prod(100)
        for rel, content in (files or {}).items():
            if isinstance(content, bytes):
                self.repo.write_bytes(rel, content)
            else:
                self.repo.write(rel, content)
        self.repo.commit(commit_message)

        rc, payload = self.check_json("--budget-exempt", "vendor sync")

        self.assertEqual(rc, 1)
        self.assertIn(code, codes(payload, "errors"))
        self.assertTrue(payload["budget"]["exempt_applied"])
        self.assertIn("PROD_NET_BUDGET_EXCEEDED", codes(payload, "warnings"))
        self.assertNotIn("PROD_NET_BUDGET_EXCEEDED", codes(payload, "errors"))

    def test_secret_leak(self) -> None:
        self.assert_still_blocks("SECRET_LEAK", files={"src/client.py": f'KEY = "{FAKE_SECRET}"\n'})

    def test_local_path_leak(self) -> None:
        self.assert_still_blocks("LOCAL_PATH_LEAK", files={"src/paths.py": f'ROOT = "{FAKE_LOCAL_PATH}"\n'})

    def test_unallowed_doc_changes(self) -> None:
        self.assert_still_blocks(
            "UNALLOWED_DOC_CHANGES",
            extra_config="  allow_doc_changes: false\n",
            files={"docs/guide.md": "# Guide\n"},
        )

    def test_binary_files(self) -> None:
        self.assert_still_blocks("BINARY_FILES_IN_DIFF", files={"assets/blob.bin": bytes(range(256))})

    def test_forbidden_ai_trailer(self) -> None:
        self.assert_still_blocks(
            "FORBIDDEN_AI_TRAILER",
            extra_config="ai_policy:\n  trailer: deny\n",
            commit_message=f"feat: vendor sync\n\n{FAKE_AI_TRAILER}",
        )

    def test_zero_prod_files(self) -> None:
        self.start(BLOCK + "  require_prod_files: true\n  max_test_net_lines: 5\n")
        self.repo.write("tests/test_app.py", TEST_BASE + lines("CASE", 20))
        self.repo.commit("test: extend cases")

        rc, payload = self.check_json("--budget-exempt", "vendor sync")

        self.assertEqual(rc, 1)
        self.assertIn("ZERO_PROD_FILES", codes(payload, "errors"))
        self.assertIn("TEST_NET_BUDGET_EXCEEDED", codes(payload, "warnings"))


class MigrationAndRenameTests(BudgetRepoCase):
    def test_val_035_433_file_migration(self) -> None:
        prod = {f"src/pkg/mod_{i}.py": f"MOD_{i} = {i}\n" for i in range(200)}
        tests = {f"tests/pkg/test_mod_{i}.py": f"def test_mod_{i}():\n    assert abs(-{i}) == {i}\n" for i in range(133)}
        moved = {f"src/old/item_{i}.py": f"ITEM_{i} = {i}\n" for i in range(100)}
        self.start(files={**prod, **tests, **moved})
        for i, (rel, text) in enumerate(prod.items()):
            self.repo.write(rel, text + f"NAME_{i} = {i}\nSIZE_{i} = {i}\n")
        for i, (rel, text) in enumerate(tests.items()):
            self.repo.write(rel, text + f"\n\ndef test_extra_{i}():\n    assert abs(-{i + 1}) == {i + 1}\n")
        self.repo.git("mv", "src/old", "src/new")
        self.repo.commit("refactor: migrate packages")

        rc, payload = self.check_json()

        self.assertEqual(rc, 0)
        self.assertEqual(codes(payload, "errors"), [])
        budget = payload["budget"]
        self.assertEqual(budget["prod"]["files"], 200)
        self.assertEqual(budget["prod"]["added"], 400)
        self.assertEqual(budget["test"]["files"], 133)
        self.assertEqual(budget["pure_renames"], 100)
        self.assertIn("PROD_NET_BUDGET_EXCEEDED", codes(payload, "warnings"))
        self.assertIn("BUDGET_ADVISORY_DEFAULT", codes(payload, "notices"))
        self.assert_wording()

    def test_val_035_pure_rename_only_prod_diff(self) -> None:
        self.start()
        self.repo.git("mv", "src/app.py", "src/core.py")
        self.repo.commit("refactor: rename app")

        rc, payload = self.check_json()

        self.assertEqual(rc, 0)
        self.assertNotIn("ZERO_PROD_FILES", all_codes(payload))
        self.assertEqual(payload["budget"]["pure_renames"], 1)
        self.assertEqual(payload["budget"]["prod"]["files"], 0)

    def test_test_only_rename_still_reports_zero_prod_files(self) -> None:
        self.start()
        self.repo.git("mv", "tests/test_app.py", "tests/test_core.py")
        self.repo.commit("test: rename app tests")

        _, payload = self.check_json()

        self.assertIn("ZERO_PROD_FILES", all_codes(payload))
        self.assertEqual(payload["budget"]["pure_renames"], 1)


class GeneratedBreakdownTests(BudgetRepoCase):
    def start_mixed(self, config: str | None = None) -> None:
        self.start(config, files={"src/old_name.py": lines("MOVED", 10)})
        self.add_prod(5)
        self.repo.write("tests/test_app.py", TEST_BASE + lines("CASE", 3))
        self.repo.write("src/proto/x_pb2.py", lines("PB", 50))
        self.repo.git("mv", "src/old_name.py", "src/new_name.py")
        self.repo.commit("feat: add proto")

    def test_val_036_breakdown_overlaps_prod_totals(self) -> None:
        self.start_mixed()

        rc, payload = self.check_json()

        self.assertEqual(rc, 0)
        budget = payload["budget"]
        self.assertEqual(budget["prod"], {"files": 2, "added": 55, "deleted": 0, "net": 55})
        self.assertEqual(budget["test"], {"files": 1, "added": 3, "deleted": 0, "net": 3})
        self.assertEqual(budget["generated"], {"files": 1, "added": 50, "deleted": 0, "net": 50})
        self.assertEqual(budget["pure_renames"], 1)
        self.assertIn("PROD_NET_BUDGET_EXCEEDED", codes(payload, "warnings"))

        _, out, _ = self.run_cli()
        self.assertIn("budget: generated=1 file(s) (+50/-0, net +50, of which prod/test) | pure_renames=1", out)

    def test_trap_1_generated_lines_can_block(self) -> None:
        self.start_mixed(NET_35)

        rc, payload = self.check_json()

        self.assertEqual(rc, 1)
        self.assertIn("PROD_NET_BUDGET_EXCEEDED", codes(payload, "errors"))


class FormattingTests(unittest.TestCase):
    def render(self, **overrides: Any) -> str:
        fields: dict[str, Any] = {"prod": LineStat(1, 5, 0, 5), "test": LineStat(), "generated": LineStat(), **overrides}
        res = CheckResult(
            "oss-pr",
            "feat/x",
            "a" * 40,
            [],
            "main",
            DiffMetrics(prod_files=["src/app.py"], prod_added=5),
            [],
            budget=BudgetReport(**fields).to_dict(),
        )
        return format_result_human("check", res)

    def test_normal_pr_has_no_budget_line(self) -> None:
        self.assertNotIn("budget:", self.render())

    def test_each_segment_appears_alone(self) -> None:
        for overrides, expected in (
            ({"generated": LineStat(1, 120, 0, 120)}, "budget: generated=1 file(s) (+120/-0, net +120, of which prod/test)"),
            ({"pure_renames": 2}, "budget: pure_renames=2"),
            ({"exempt_reason": "vendor sync", "exempt_applied": True}, "budget: exempt: vendor sync (applied)"),
            ({"exempt_reason": "vendor sync"}, "budget: exempt: vendor sync (not needed)"),
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, self.render(**overrides).splitlines())

    def test_all_segments_share_one_line(self) -> None:
        out = self.render(generated=LineStat(1, 120, 0, 120), pure_renames=2, exempt_reason="vendor sync", exempt_applied=True)
        self.assertIn(
            "budget: generated=1 file(s) (+120/-0, net +120, of which prod/test) | pure_renames=2 | exempt: vendor sync (applied)",
            out.splitlines(),
        )
        self.assertIsNone(BANNED_WORDS.search(out))


class VerifyForwardingTests(BudgetRepoCase):
    def test_verify_receipt_forwards_budget(self) -> None:
        self.start()
        self.add_prod(5)
        sha = self.repo.commit("feat: small change")
        rcpt = self.repo.write_receipt(make_receipt(sha))

        res = verify_receipt(self.repo.root, rcpt, profile_defaults("oss-pr"), now_override=FIXED_NOW)

        self.assertTrue(res.passed, res.findings)
        self.assertIsNotNone(res.budget)
        assert res.check_result is not None
        self.assertEqual(res.budget, res.check_result.budget)
        self.assertEqual(res.budget["prod"], {"files": 1, "added": 5, "deleted": 0, "net": 5})


if __name__ == "__main__":
    unittest.main()
