"""Unit tests for config profiles, minimal YAML parser, and base-ref config loading."""

from __future__ import annotations

import contextlib
import io
import os
import unittest

from tests.helpers import TempGitRepo

from no_slop_pr.cli import main
from no_slop_pr.config import (
    FEATURE_BUDGET_DEFAULTS,
    L2_MAX_PROD_ADDED_LINES,
    VALID_TIERS,
    AiPolicyConfig,
    BudgetConfig,
    ConfigError,
    ReproVerifyConfig,
    VerifyConfig,
    apply_tier_budget,
    budget_blocks,
    build_config,
    load_config,
    parse_minimal_yaml,
    profile_defaults,
    render_config_yaml,
)
from no_slop_pr.formatting import format_result_human, format_triage_human
from no_slop_pr.models import CheckResult, Finding, VerifyResult, notice, warn


class TestConfig(unittest.TestCase):
    def test_builtin_profiles_differ_and_include_internal_dev_soft_warnings(self) -> None:
        oss = profile_defaults("oss-pr")
        dev = profile_defaults("internal-dev")
        self.assertEqual(oss.budget.max_prod_net_lines, 35)
        self.assertFalse(oss.budget.allow_doc_changes)
        self.assertIsNone(oss.budget.warn_prod_net_lines)

        self.assertIsNone(dev.budget.max_prod_net_lines)
        self.assertTrue(dev.budget.allow_doc_changes)
        self.assertFalse(dev.budget.require_prod_files)
        self.assertEqual(dev.budget.warn_prod_net_lines, 400)
        self.assertEqual(dev.budget.warn_prod_files, 10)
        self.assertTrue(oss.checks.block_secrets and oss.checks.block_local_paths)
        self.assertTrue(dev.checks.block_secrets and dev.checks.block_local_paths)

    def test_split_secret_and_local_path_toggles_and_legacy_compat(self) -> None:
        split = build_config(parse_minimal_yaml("checks:\n  block_secrets: true\n  block_local_paths: false\n"))
        self.assertTrue(split.checks.block_secrets)
        self.assertFalse(split.checks.block_local_paths)

        legacy_off = build_config(parse_minimal_yaml("checks:\n  block_secrets_and_paths: false\n"))
        self.assertFalse(legacy_off.checks.block_secrets)
        self.assertFalse(legacy_off.checks.block_local_paths)

        legacy_override = build_config(
            parse_minimal_yaml("checks:\n  block_secrets_and_paths: true\n  block_local_paths: false\n")
        )
        self.assertTrue(legacy_override.checks.block_secrets)
        self.assertFalse(legacy_override.checks.block_local_paths)

        with self.assertRaises(ConfigError):
            build_config(parse_minimal_yaml("checks:\n  block_secrets_and_paths: 'yes'\n"))

    def test_render_config_yaml_and_example_roundtrip(self) -> None:
        for prof in ("oss-pr", "internal-dev"):
            rendered = render_config_yaml(prof)
            self.assertIn("\nrun:\n", rendered)
            self.assertIn('  setup_cmd: ""\n', rendered)
            self.assertIn("  hydrate_max_bytes: 25000\n", rendered)
            self.assertIn("  max_tokens: null\n", rendered)
            self.assertIn("  max_cost_usd: null\n", rendered)
            self.assertIn("  review_lane: auto\n", rendered)
            self.assertIn('  coder_retry_model: ""\n', rendered)
            self.assertIn("  protected_paths:\n", rendered)
            self.assertIn("  ignore_paths: []\n", rendered)
            cfg = build_config(parse_minimal_yaml(rendered))
            self.assertEqual(cfg, profile_defaults(prof))

        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        example = os.path.join(repo_root, ".no-slop-pr.example.yml")
        cfg = load_config(repo_root, config_path=example)
        self.assertEqual(cfg.profile, "oss-pr")
        self.assertEqual(cfg.budget.max_prod_net_lines, 35)

    def test_bom_quotes_comments_and_lists(self) -> None:
        yml = (
            "\ufeff# BOM + comment\n"
            "profile: oss-pr # inline\n"
            "budget:\n"
            "  max_prod_net_lines: 70\n"
            "  max_prod_added_lines: null\n"
            "  allow_doc_changes: true\n"
            "checks:\n"
            "  extra_blocked_patterns:\n"
            "    - \"secret # not comment\"\n"
            "    - 'codename''s'\n"
            "  ignore_paths: [\"vendor/**\", 'generated/*']\n"
            "verify:\n"
            "  max_receipt_age_hours: 12.5\n"
        )
        cfg = build_config(parse_minimal_yaml(yml))
        self.assertEqual(cfg.budget.max_prod_net_lines, 70)
        self.assertIsNone(cfg.budget.max_prod_added_lines)
        self.assertTrue(cfg.budget.allow_doc_changes)
        self.assertEqual(cfg.checks.extra_blocked_patterns, ("secret # not comment", "codename's"))
        self.assertEqual(cfg.checks.ignore_paths, ("vendor/**", "generated/*"))
        self.assertEqual(cfg.verify.max_receipt_age_hours, 12.5)

    def test_empty_scalar_and_invalid_yaml_raise_config_error(self) -> None:
        bad_cases = [
            "budget:\n  max_prod_net_lines:\n",  # empty scalar must NOT silently become unlimited!
            "budget:\n  allow_doc_changes:\n",
            "unknown_top: true\n",
            "profile: invalid\n",
            "budget:\n  nonexistent_key: 10\n",
            "budget:\n\tmax_prod_net_lines: 10\n",
            "budget:\n  max_prod_net_lines: 'thirty'\n",
            "budget:\n  max_prod_net_lines: true\n",
            "budget:\n  max_prod_net_lines: -5\n",
            "checks:\n  block_ai_trailers: 'yes'\n",
            "checks:\n  extra_blocked_patterns: ['[bad(regex']\n",
            "verify:\n  max_receipt_age_hours: 0\n",
            "budget:\n  nested:\n    deep: 1\n",
            "profile: &anchor oss-pr\n",
            "profile: |\n  oss-pr\n",
        ]
        for idx, snippet in enumerate(bad_cases):
            with self.subTest(case=idx, snippet=snippet):
                with self.assertRaises(ConfigError):
                    build_config(parse_minimal_yaml(snippet))

    def test_load_config_reads_base_ref_and_ignores_untrusted_pr_branch_config(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/a.py", "x = 1\n")
            repo.commit("chore: base without config")
            repo.checkout_new("feat/tamper")
            # PR attempts to switch profile to internal-dev via .no-slop-pr.yml
            repo.write(".no-slop-pr.yml", "profile: internal-dev\n")
            repo.commit("chore: add untrusted config on PR branch")

            # Loading against base `main` must ignore PR branch's .no-slop-pr.yml!
            cfg = load_config(repo.root, base_ref="main")
            self.assertEqual(cfg.profile, "oss-pr")
            self.assertIsNone(cfg.source_path)

            # Explicit --config still works for operator overrides
            explicit = load_config(repo.root, base_ref="main", config_path=os.path.join(repo.root, ".no-slop-pr.yml"))
            self.assertEqual(explicit.profile, "internal-dev")

            # Config committed on base `main` IS loaded
            repo.git("checkout", "main")
            repo.write(".no-slop-pr.yml", "profile: oss-pr\nbudget:\n  max_prod_net_lines: 55\n")
            repo.commit("chore: set repo gate policy on main")
            repo.git("checkout", "feat/tamper")
            loaded = load_config(repo.root, base_ref="main")
            self.assertEqual(loaded.budget.max_prod_net_lines, 55)
            self.assertEqual(loaded.source_path, "main:.no-slop-pr.yml")

            # --no-config bypasses base config
            ignored = load_config(repo.root, base_ref="main", no_config=True)
            self.assertEqual(ignored.budget.max_prod_net_lines, 35)

    def test_run_policy_section_defaults_parsing_and_validation(self) -> None:
        oss = profile_defaults("oss-pr")
        dev = profile_defaults("internal-dev")
        self.assertEqual((oss.run.issue_policy, oss.run.max_rounds), ("require-endorsement", 2))
        self.assertEqual((dev.run.issue_policy, dev.run.max_rounds), ("trust-issue", 2))
        self.assertIn(".github/workflows/", oss.run.protected_paths)
        self.assertIn(".github/actions/", oss.run.protected_paths)
        self.assertIn(".no-slop-pr.yml", oss.run.protected_paths)
        self.assertIn("GEMINI.md", oss.run.protected_paths)
        self.assertIn(".mcp.json", oss.run.protected_paths)
        self.assertIn(".pre-commit-config.yaml", oss.run.protected_paths)

        with self.assertRaises(ConfigError) as ctx:
            build_config(parse_minimal_yaml("run:\n  timeout: 60\n"))
        for expected_key in (
            "issue_policy",
            "max_rounds",
            "protected_paths",
            "setup_cmd",
            "hydrate_max_bytes",
            "max_tokens",
            "max_cost_usd",
            "review_lane",
            "coder_retry_model",
        ):
            self.assertIn(expected_key, str(ctx.exception))

        yml = (
            "profile: oss-pr\n"
            "run:\n"
            "  issue_policy: always-strict\n"
            "  max_rounds: 4\n"
            "  setup_cmd: \"pip install -e .\"\n"
            "  hydrate_max_bytes: 12000\n"
            "  max_tokens: 50000\n"
            "  max_cost_usd: 0.75\n"
            "  review_lane: dual\n"
            "  coder_retry_model: claude-opus-5\n"
            "  protected_paths:\n"
            "    - .github/workflows/\n"
            "    - deploy/**\n"
            "    - Makefile\n"
        )
        cfg = build_config(parse_minimal_yaml(yml))
        self.assertEqual(cfg.run.issue_policy, "always-strict")
        self.assertEqual(cfg.run.max_rounds, 4)
        self.assertEqual(cfg.run.setup_cmd, "pip install -e .")
        self.assertEqual(cfg.run.hydrate_max_bytes, 12000)
        self.assertEqual(cfg.run.max_tokens, 50000)
        self.assertAlmostEqual(cfg.run.max_cost_usd or 0.0, 0.75)
        self.assertEqual(cfg.run.review_lane, "dual")
        self.assertEqual(cfg.run.coder_retry_model, "claude-opus-5")
        self.assertEqual(cfg.run.protected_paths, (".github/workflows/", "deploy/**", "Makefile"))

        zero_hydrate = build_config(
            parse_minimal_yaml(
                "run:\n  hydrate_max_bytes: 0\n  max_tokens: null\n  max_cost_usd: null\n"
                "  review_lane: fast\n  coder_retry_model: null\n"
            )
        )
        self.assertEqual(zero_hydrate.run.hydrate_max_bytes, 0)
        self.assertIsNone(zero_hydrate.run.max_tokens)
        self.assertIsNone(zero_hydrate.run.max_cost_usd)
        self.assertEqual(zero_hydrate.run.review_lane, "fast")
        self.assertEqual(zero_hydrate.run.coder_retry_model, "")

        empty_setup = build_config(parse_minimal_yaml('run:\n  setup_cmd: ""\n  coder_retry_model: ""\n'))
        self.assertEqual(empty_setup.run.setup_cmd, "")
        self.assertEqual(empty_setup.run.coder_retry_model, "")
        null_setup = build_config(parse_minimal_yaml("run:\n  setup_cmd: null\n"))
        self.assertEqual(null_setup.run.setup_cmd, "")

        for bad in (
            "run:\n  issue_policy: invalid-mode\n",
            "run:\n  max_rounds: 0\n",
            "run:\n  max_rounds: 6\n",
            "run:\n  protected_paths: ['']\n",
            "run:\n  setup_cmd: true\n",
            "run:\n  setup_cmd: 123\n",
            "run:\n  hydrate_max_bytes: -1\n",
            "run:\n  hydrate_max_bytes: true\n",
            "run:\n  max_tokens: 0\n",
            "run:\n  max_tokens: -10\n",
            "run:\n  max_cost_usd: 0\n",
            "run:\n  max_cost_usd: -0.5\n",
            "run:\n  max_cost_usd: true\n",
            "run:\n  review_lane: triple\n",
            "run:\n  review_lane: true\n",
            "run:\n  coder_retry_model: '-bad-flag'\n",
            "run:\n  coder_retry_model: 'model with spaces'\n",
            "run:\n  coder_retry_model: 123\n",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigError):
                    build_config(parse_minimal_yaml(bad))

    def test_apply_tier_budget_l1_l2_and_stricter_repo_config(self) -> None:
        oss = profile_defaults("oss-pr")
        self.assertEqual(apply_tier_budget(oss, None), oss)
        self.assertEqual(apply_tier_budget(oss, "L1"), oss)

        oss_l2 = apply_tier_budget(oss, "L2")
        self.assertEqual(oss_l2.budget.max_prod_net_lines, 70)
        self.assertEqual(oss_l2.budget.max_prod_added_lines, 110)
        self.assertEqual(oss_l2.budget.max_test_net_lines, 90)
        self.assertFalse(oss_l2.budget.allow_doc_changes)
        self.assertTrue(oss_l2.budget.require_prod_files)

        # Starter rendered config still lifts cleanly to L2
        rendered_cfg = build_config(parse_minimal_yaml(render_config_yaml("oss-pr")))
        rendered_l2 = apply_tier_budget(rendered_cfg, "L2")
        self.assertEqual((rendered_l2.budget.max_prod_net_lines, rendered_l2.budget.max_prod_added_lines), (70, 110))

        # Stricter repo caps (<35 / <65) are preserved under L2
        strict = build_config(parse_minimal_yaml("profile: oss-pr\nbudget:\n  max_prod_net_lines: 20\n  max_prod_added_lines: 40\n"))
        strict_l2 = apply_tier_budget(strict, "L2")
        self.assertEqual((strict_l2.budget.max_prod_net_lines, strict_l2.budget.max_prod_added_lines), (20, 40))

        # Looser repo caps (>70 / >110) are not lowered
        loose = build_config(parse_minimal_yaml("profile: oss-pr\nbudget:\n  max_prod_net_lines: 90\n  max_prod_added_lines: 150\n"))
        loose_l2 = apply_tier_budget(loose, "L2")
        self.assertEqual((loose_l2.budget.max_prod_net_lines, loose_l2.budget.max_prod_added_lines), (90, 150))

        # internal-dev remains unlimited
        dev = profile_defaults("internal-dev")
        self.assertEqual(apply_tier_budget(dev, "L2"), dev)

        with self.assertRaises(ConfigError):
            apply_tier_budget(oss, "L3")


class TestF1ConfigAndNotices(unittest.TestCase):
    def _cfg(self, text: str):
        return build_config(parse_minimal_yaml(text))

    def _assert_config_error(self, text: str, *names: str) -> None:
        with self.assertRaises(ConfigError) as ctx:
            self._cfg(text)
        for name in names:
            self.assertIn(name, str(ctx.exception))

    def _assert_check_exits_2(self, text: str, name: str) -> None:
        with TempGitRepo() as repo:
            repo.write(".no-slop-pr.yml", text)
            repo.commit("chore: base config")
            repo.checkout_new("feat/change")
            repo.write("src/a.py", "x = 1\n")
            repo.commit("feat: change")
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(["check", "--repo", repo.root, "--base", "main", "--head", "feat/change"])
            self.assertEqual(code, 2, err.getvalue())
            self.assertIn(name, err.getvalue())

    def test_val_001_nested_and_unknown_sections_rejected(self) -> None:
        for text, name in (
            ("budget:\n  nested:\n    deep: 1\n", "nested"),
            ("boundaries:\n  a: 1\n", "boundaries"),
        ):
            with self.subTest(name=name):
                self._assert_config_error(text, name)
                self._assert_check_exits_2(text, name)

    def test_val_002_errors_name_section_and_key(self) -> None:
        for text, name in (
            ("ai_policy:\n  trailer: denny\n", "ai_policy.trailer"),
            ("repro_verify:\n  timeout_sec: true\n", "repro_verify.timeout_sec"),
            ("budget:\n  explicit_keys: []\n", "budget.explicit_keys"),
        ):
            with self.subTest(name=name):
                self._assert_config_error(text, name)
                self._assert_check_exits_2(text, name)

    def test_explicit_keys_rejected_by_build_config_and_hidden_from_valid_keys(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            build_config({"budget": {"explicit_keys": []}})
        self.assertIn("budget.explicit_keys", str(ctx.exception))
        with self.assertRaises(ConfigError) as ctx:
            parse_minimal_yaml("budget:\n  bogus: 1\n")
        self.assertIn("budget.bogus", str(ctx.exception))
        self.assertNotIn("explicit_keys", str(ctx.exception))

    def test_budget_enforce_validation(self) -> None:
        self.assertEqual(BudgetConfig().enforce, "warn")
        self.assertEqual(self._cfg("budget:\n  enforce: block\n").budget.enforce, "block")
        for bad in ("deny", "true", "null"):
            with self.subTest(bad=bad):
                self._assert_config_error(f"budget:\n  enforce: {bad}\n", "budget.enforce")

    def test_budget_blocks_semantics(self) -> None:
        key, other = "max_prod_net_lines", "max_prod_added_lines"
        default = self._cfg("").budget
        self.assertEqual(default.explicit_keys, ())
        self.assertFalse(budget_blocks(default, key))

        single = self._cfg(f"budget:\n  {key}: 40\n").budget
        self.assertEqual(single.explicit_keys, (key,))
        self.assertTrue(budget_blocks(single, key))
        self.assertFalse(budget_blocks(single, other))

        warn_all = self._cfg(f"budget:\n  {key}: 40\n  enforce: warn\n").budget
        self.assertEqual(warn_all.explicit_keys, ("enforce", key))
        self.assertFalse(budget_blocks(warn_all, key))

        block_all = self._cfg("budget:\n  enforce: block\n").budget
        self.assertTrue(budget_blocks(block_all, key))
        self.assertTrue(budget_blocks(block_all, other))

    def test_apply_tier_budget_preserves_provenance(self) -> None:
        cfg = self._cfg("budget:\n  max_prod_net_lines: 40\n  enforce: block\n")
        tiered = apply_tier_budget(cfg, "L2")
        self.assertEqual(tiered.budget.max_prod_net_lines, 70)
        self.assertEqual(tiered.budget.enforce, "block")
        self.assertEqual(tiered.budget.explicit_keys, cfg.budget.explicit_keys)

    def test_explicit_keys_do_not_affect_equality_or_repr(self) -> None:
        self.assertEqual(BudgetConfig(explicit_keys=("enforce",)), BudgetConfig())
        self.assertNotIn("explicit_keys", repr(BudgetConfig()))

    def test_ai_policy_defaults_and_valid_values(self) -> None:
        self.assertEqual(self._cfg("").ai_policy, AiPolicyConfig())
        cfg = self._cfg(
            "ai_policy:\n  contribution: allowed\n  disclosure: always\n  location: pr_body\n"
            "  description: human_written\n  marker: Made with AI\n  trailer: deny\n"
        )
        self.assertEqual(
            cfg.ai_policy,
            AiPolicyConfig("allowed", "always", "pr_body", "human_written", "Made with AI", "deny"),
        )

    def test_ai_policy_invalid_values(self) -> None:
        for key in ("contribution", "disclosure", "location", "description", "trailer"):
            with self.subTest(key=key):
                self._assert_config_error(f"ai_policy:\n  {key}: bogus\n", f"ai_policy.{key}")
        self._assert_config_error('ai_policy:\n  marker: ""\n', "ai_policy.marker")

    def test_ai_policy_trailer_resolution(self) -> None:
        for text, expected in (
            ("", "notice"),
            ("checks:\n  block_ai_trailers: false\n", "allow"),
            ("checks:\n  block_ai_trailers: true\n", "deny"),
            ("checks:\n  block_ai_trailers: true\nai_policy:\n  trailer: allow\n", "allow"),
            ("checks:\n  block_ai_trailers: false\nai_policy:\n  trailer: deny\n", "deny"),
        ):
            with self.subTest(text=text):
                self.assertEqual(self._cfg(text).ai_policy.trailer, expected)

    def test_ai_policy_trailer_location_conflicts(self) -> None:
        self._assert_config_error(
            "ai_policy:\n  trailer: deny\n  location: commit_trailer\n",
            "ai_policy.trailer",
            "ai_policy.location",
        )
        self._assert_config_error(
            "checks:\n  block_ai_trailers: true\nai_policy:\n  location: commit_trailer\n",
            "checks.block_ai_trailers",
            "ai_policy.location",
        )
        for text in (
            "ai_policy:\n  location: commit_trailer\n",
            "checks:\n  block_ai_trailers: true\nai_policy:\n  trailer: notice\n  location: commit_trailer\n",
        ):
            with self.subTest(text=text):
                self.assertEqual(self._cfg(text).ai_policy.trailer, "notice")

    def test_repro_verify_defaults_values_and_null_strings(self) -> None:
        self.assertEqual(self._cfg("").repro_verify, ReproVerifyConfig())
        rv = self._cfg(
            "repro_verify:\n  setup_cmd: null\n  build_cmd: null\n  test_cmd: null\n"
            "  junit_path: null\n  timeout_sec: 60\n  reruns: 0\n"
        ).repro_verify
        self.assertEqual((rv.setup_cmd, rv.build_cmd, rv.test_cmd, rv.junit_path), ("", "", "", ""))
        self.assertEqual((rv.timeout_sec, rv.reruns), (60, 0))
        self.assertEqual(self._cfg("repro_verify:\n  test_cmd: pytest -q\n").repro_verify.test_cmd, "pytest -q")

    def test_repro_verify_invalid_integers(self) -> None:
        for key, values in (("timeout_sec", ("0", "-1", "true", "'60'")), ("reruns", ("-1", "true"))):
            for value in values:
                with self.subTest(key=key, value=value):
                    self._assert_config_error(f"repro_verify:\n  {key}: {value}\n", f"repro_verify.{key}")

    def test_repro_verify_glob_lists(self) -> None:
        for key in ("test_globs", "support_globs"):
            with self.subTest(key=key):
                expected = ("spec/**", "**/*.spec.ts")
                block = f'repro_verify:\n  {key}:\n    - spec/**\n    - "**/*.spec.ts"\n'
                inline = f'repro_verify:\n  {key}: [spec/**, "**/*.spec.ts"]\n'
                self.assertEqual(getattr(self._cfg(block).repro_verify, key), expected)
                self.assertEqual(getattr(self._cfg(inline).repro_verify, key), expected)
                for empty in ('""', '"  "'):
                    self._assert_config_error(f"repro_verify:\n  {key}: [{empty}]\n", f"repro_verify.{key}")

    def test_render_round_trip_with_new_sections(self) -> None:
        for prof in ("oss-pr", "internal-dev"):
            with self.subTest(profile=prof):
                rendered = render_config_yaml(prof)
                for expected in ("  enforce: warn\n", "\nai_policy:\n", "  trailer: notice\n", "\nrepro_verify:\n"):
                    self.assertIn(expected, rendered)
                self.assertNotIn("explicit_keys", rendered)
                cfg = build_config(parse_minimal_yaml(rendered))
                self.assertEqual(cfg, profile_defaults(prof))
                self.assertIs(budget_blocks(cfg.budget, "max_prod_net_lines"), False)

    def test_notice_helper_and_result_payload(self) -> None:
        findings: list[Finding] = []
        notice(findings, "N1", "fyi", "a.py", 3)
        self.assertEqual(findings, [Finding("N1", "notice", "fyi", "a.py", 3)])
        warn(findings, "W1", "careful")
        for cls in (CheckResult, VerifyResult):
            with self.subTest(cls=cls.__name__):
                res = cls("oss-pr", "feature", "a" * 40, findings)
                payload = res.to_dict()
                self.assertTrue(res.passed)
                self.assertEqual([f.code for f in res.notices], ["N1"])
                self.assertEqual([f.code for f in res.warnings], ["W1"])
                self.assertEqual((payload["verdict"], payload["error_count"], payload["warning_count"]), ("PASS", 0, 1))
                self.assertEqual(payload["notice_count"], 1)
                self.assertEqual(payload["notices"], [findings[0].to_dict()])
                self.assertEqual(len(payload["findings"]), 2)
                for key in ("budget", "ai_policy", "repro_verify"):
                    self.assertIsNone(payload[key])
        res = CheckResult("oss-pr", "feature", "a" * 40, budget={"enforce": "warn"})
        self.assertEqual(res.to_dict()["budget"], {"enforce": "warn"})

    def test_human_output_prints_notices_only_when_present(self) -> None:
        findings = [Finding("N1", "notice", "fyi")]
        triage = {
            "verdict": "GO",
            "reviewer_model": "m",
            "complexity_tier": "L1",
            "summary": "s",
            "caller_reachability": "r",
            "niche_preconditions": [],
            "risk_flags": [],
            "minimal_fix_plan": "",
            "evidence_refs": [],
        }

        def render_result(items: list[Finding]) -> str:
            return format_result_human("check", CheckResult("oss-pr", "feature", "a" * 40, items, base_ref="main"))

        def render_triage(items: list[Finding]) -> str:
            return format_triage_human(triage, mode="issue", adapter="custom", findings=items)

        for render in (render_result, render_triage):
            with self.subTest(render=render.__name__):
                self.assertNotIn("NOTICES:", render([]))
                text = render(findings)
                self.assertIn("NOTICES:", text)
                self.assertIn("N1", text)
                self.assertIn("fyi", text)
        self.assertIn("  i [N1] fyi", render_triage(findings))


class TestV06FeatureTierAndVerifyConfig(unittest.TestCase):
    def test_feature_tier_budget_and_verify_defaults(self) -> None:
        self.assertEqual(VALID_TIERS, ("L1", "L2", "feature"))
        self.assertEqual(L2_MAX_PROD_ADDED_LINES, 110)
        expected = {
            "max_prod_net_lines": 400,
            "max_prod_added_lines": 600,
            "max_test_net_lines": 400,
            "max_test_added_lines": 600,
            "allow_doc_changes": True,
            "require_prod_files": True,
            "warn_prod_net_lines": 400,
        }
        self.assertEqual(FEATURE_BUDGET_DEFAULTS, expected)

        for label, cfg in (
            ("default", profile_defaults("oss-pr")),
            ("rendered", build_config(parse_minimal_yaml(render_config_yaml("oss-pr")))),
        ):
            with self.subTest(config=label):
                lifted = apply_tier_budget(cfg, "feature")
                for key, value in expected.items():
                    self.assertEqual(getattr(lifted.budget, key), value, key)
                self.assertEqual(lifted.budget.enforce, "warn")
                self.assertEqual(lifted.budget.explicit_keys, cfg.budget.explicit_keys)

        strict = build_config(parse_minimal_yaml("profile: oss-pr\nbudget:\n  max_prod_net_lines: 20\n"))
        self.assertEqual(apply_tier_budget(strict, "feature").budget.max_prod_net_lines, 20)
        self.assertEqual(apply_tier_budget(profile_defaults("internal-dev"), "feature"), profile_defaults("internal-dev"))
        with self.assertRaises(ConfigError):
            apply_tier_budget(profile_defaults("oss-pr"), "L3")

        defaults = VerifyConfig()
        self.assertEqual(defaults.max_dup_check_age_minutes, 15.0)
        self.assertIs(defaults.require_feature_branch, False)
        self.assertIs(defaults.require_distinct_session_ids, False)

        custom_yml = (
            "verify:\n"
            "  max_dup_check_age_minutes: 30.5\n"
            "  require_feature_branch: true\n"
            "  require_distinct_session_ids: true\n"
        )
        custom = build_config(parse_minimal_yaml(custom_yml))
        self.assertEqual(custom.verify.max_dup_check_age_minutes, 30.5)
        self.assertTrue(custom.verify.require_feature_branch)
        self.assertTrue(custom.verify.require_distinct_session_ids)
        self.assertEqual(build_config(parse_minimal_yaml(render_config_yaml(custom))), custom)

        for snippet in (
            "verify:\n  max_dup_check_age_minutes: true\n",
            "verify:\n  max_dup_check_age_minutes: 0\n",
            "verify:\n  max_dup_check_age_minutes: -1.5\n",
            "verify:\n  require_feature_branch: 1\n",
            "verify:\n  require_feature_branch: 'true'\n",
            "verify:\n  require_distinct_session_ids: 1\n",
            "verify:\n  require_distinct_session_ids: 'true'\n",
        ):
            with self.subTest(snippet=snippet):
                with self.assertRaises(ConfigError):
                    build_config(parse_minimal_yaml(snippet))


if __name__ == "__main__":
    unittest.main()
