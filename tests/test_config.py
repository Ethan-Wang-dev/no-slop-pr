"""Unit tests for config profiles, minimal YAML parser, and base-ref config loading."""

from __future__ import annotations

import os
import unittest

from tests.helpers import TempGitRepo

from no_slop_pr.config import (
    ConfigError,
    build_config,
    load_config,
    parse_minimal_yaml,
    profile_defaults,
    render_config_yaml,
)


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
            cfg = build_config(parse_minimal_yaml(render_config_yaml(prof)))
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
        for expected_key in ("issue_policy", "max_rounds", "protected_paths"):
            self.assertIn(expected_key, str(ctx.exception))

        yml = (
            "profile: oss-pr\n"
            "run:\n"
            "  issue_policy: always-strict\n"
            "  max_rounds: 4\n"
            "  protected_paths:\n"
            "    - .github/workflows/\n"
            "    - deploy/**\n"
            "    - Makefile\n"
        )
        cfg = build_config(parse_minimal_yaml(yml))
        self.assertEqual(cfg.run.issue_policy, "always-strict")
        self.assertEqual(cfg.run.max_rounds, 4)
        self.assertEqual(cfg.run.protected_paths, (".github/workflows/", "deploy/**", "Makefile"))

        for bad in (
            "run:\n  issue_policy: invalid-mode\n",
            "run:\n  max_rounds: 0\n",
            "run:\n  max_rounds: 6\n",
            "run:\n  protected_paths: ['']\n",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigError):
                    build_config(parse_minimal_yaml(bad))


if __name__ == "__main__":
    unittest.main()
