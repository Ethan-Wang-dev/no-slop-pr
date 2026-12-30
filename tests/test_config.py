"""Unit tests for config profiles and minimal `.no-slop-pr.yml` parser."""

from __future__ import annotations

import os
import tempfile
import unittest

from tests.helpers import TempGitRepo  # noqa: F401 (sets sys.path)

from no_slop_pr.config import (
    ConfigError,
    build_config,
    load_config,
    parse_minimal_yaml,
    profile_defaults,
    render_config_yaml,
)


class TestConfig(unittest.TestCase):
    def test_builtin_profiles_differ(self) -> None:
        oss = profile_defaults("oss-pr")
        dev = profile_defaults("internal-dev")

        self.assertEqual(oss.profile, "oss-pr")
        self.assertEqual(oss.budget.max_prod_net_lines, 35)
        self.assertEqual(oss.budget.max_test_net_lines, 90)
        self.assertFalse(oss.budget.allow_doc_changes)
        self.assertTrue(oss.budget.require_prod_files)

        self.assertEqual(dev.profile, "internal-dev")
        self.assertIsNone(dev.budget.max_prod_net_lines)
        self.assertIsNone(dev.budget.max_test_net_lines)
        self.assertTrue(dev.budget.allow_doc_changes)
        self.assertFalse(dev.budget.require_prod_files)

    def test_render_config_yaml_roundtrips_for_both_profiles(self) -> None:
        for prof in ("oss-pr", "internal-dev"):
            text = render_config_yaml(prof)
            parsed = parse_minimal_yaml(text)
            cfg = build_config(parsed)
            self.assertEqual(cfg.profile, prof)
            self.assertEqual(cfg.budget, profile_defaults(prof).budget)
            self.assertEqual(cfg.checks, profile_defaults(prof).checks)
            self.assertEqual(cfg.verify, profile_defaults(prof).verify)

    def test_example_yaml_in_repo_parses_cleanly(self) -> None:
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        example = os.path.join(repo_root, ".no-slop-pr.example.yml")
        cfg = load_config(repo_root, config_path=example)
        self.assertEqual(cfg.profile, "oss-pr")
        self.assertEqual(cfg.budget.max_prod_net_lines, 35)
        self.assertEqual(cfg.verify.max_receipt_age_hours, 6.0)

    def test_parse_block_and_inline_lists_quotes_and_comments(self) -> None:
        yml = """
# Top comment
profile: oss-pr # inline comment

budget:
  max_prod_net_lines: 70
  max_prod_added_lines: null
  allow_doc_changes: true # should unlock max_doc_files automatically

checks:
  extra_blocked_patterns:
    - "secret # not a comment"
    - 'internal_codename''s'
  ignore_paths: ["vendor/**", 'generated/*']

verify:
  normalize_model_family: true
  max_receipt_age_hours: 12.5
"""
        cfg = build_config(parse_minimal_yaml(yml))
        self.assertEqual(cfg.budget.max_prod_net_lines, 70)
        self.assertIsNone(cfg.budget.max_prod_added_lines)
        self.assertTrue(cfg.budget.allow_doc_changes)
        self.assertIsNone(cfg.budget.max_doc_files)
        self.assertEqual(
            cfg.checks.extra_blocked_patterns,
            ("secret # not a comment", "internal_codename's"),
        )
        self.assertEqual(cfg.checks.ignore_paths, ("vendor/**", "generated/*"))
        self.assertTrue(cfg.verify.normalize_model_family)
        self.assertEqual(cfg.verify.max_receipt_age_hours, 12.5)

    def test_unknown_keys_and_bad_syntax_raise_config_error(self) -> None:
        bad_cases = [
            "unknown_top: true\n",
            "profile: invalid-profile\n",
            "budget:\n  nonexistent_key: 10\n",
            "budget:\n\tmax_prod_net_lines: 10\n",
            "budget:\n  max_prod_net_lines: 'thirty'\n",
            "budget:\n  max_prod_net_lines: true\n",
            "budget:\n  max_prod_net_lines: -5\n",
            "checks:\n  block_ai_trailers: 'yes'\n",
            "checks:\n  extra_blocked_patterns: '[unclosed'\n",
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

    def test_load_config_auto_discovers_and_honors_no_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, ".no-slop-pr.yml")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write("profile: oss-pr\nbudget:\n  max_prod_net_lines: 50\n")

            loaded = load_config(tmp)
            self.assertEqual(loaded.budget.max_prod_net_lines, 50)
            self.assertEqual(loaded.source_path, cfg_path)

            ignored = load_config(tmp, no_config=True)
            self.assertEqual(ignored.budget.max_prod_net_lines, 35)
            self.assertIsNone(ignored.source_path)

            with self.assertRaises(ConfigError):
                load_config(tmp, config_path=os.path.join(tmp, "missing.yml"))


if __name__ == "__main__":
    unittest.main()
