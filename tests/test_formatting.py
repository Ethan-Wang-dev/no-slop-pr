"""Unit tests for Controversy Transparency Banner and review/nit human formatting."""

from __future__ import annotations

import os
import tempfile
import unittest

import tests.helpers  # noqa: F401 - ensures src/ is on sys.path

from no_slop_pr.formatting import build_controversy_banner, format_review_human
from no_slop_pr.models import VerifyResult


def _verify_result() -> VerifyResult:
    return VerifyResult(
        profile="oss-pr",
        branch="fix/test",
        head_sha="a" * 40,
        findings=[],
        receipt_path="/tmp/fake-receipt.json",
    )


class TestControversyBannerAndFormatting(unittest.TestCase):
    def test_clean_runs_produce_no_banner(self) -> None:
        self.assertEqual(build_controversy_banner([]), "")
        self.assertEqual(build_controversy_banner(None), "")
        clean = [
            {
                "round_num": 1,
                "caller_reachability": "verified",
                "score_total": 85,
                "effective_max": 100,
                "summary": "Minimal narrow fix with regression test; no regression found.",
                "verdict": "SHIP",
                "angle_b_verdict": "APPROVE",
                "failure_mode_hits": [],
                "vetoes": [],
                "blocking_issues": [],
            },
            {
                "round_num": 2,
                "caller_reachability": "verified",
                "score_total": 77,
                "effective_max": 90,
                "summary": "Clean calibrated patch avoids regressions and adds regression tests.",
                "verdict": "SHIP",
                "angle_b_verdict": "APPROVE",
            },
        ]
        self.assertEqual(build_controversy_banner(clean), "")

    def test_banner_triggers_and_quotes_dissent_verbatim(self) -> None:
        cases = [
            ("unverified_reach", {"caller_reachability": "unverified", "summary": "Could not confirm upstream entry point."}),
            ("unreachable_reach", {"caller_reachability": "unreachable", "summary": "Guarded upstream."}),
            ("narrowed_symptom", {"caller_reachability": "verified", "summary": "Original symptom narrowed after retry."}),
            ("disputed_contract", {"caller_reachability": "verified", "blocking_issues": ["disputed_contract on empty string"]}),
            ("regression_hit", {"caller_reachability": "verified", "failure_mode_hits": ["regression"], "summary": "Watch out."}),
            ("regression_prose", {"caller_reachability": "verified", "summary": "Introduces a regression on Windows paths."}),
            ("score_below_85", {"caller_reachability": "verified", "score_total": 84, "effective_max": 100, "summary": "Too bulky."}),
            ("score_below_85_cal90", {"caller_reachability": "verified", "score_total": 76, "effective_max": 90, "summary": "Below 85% ceiling."}),
        ]
        for name, entry in cases:
            with self.subTest(name=name):
                banner = build_controversy_banner([{"round_num": 1, **entry}])
                self.assertTrue(banner.startswith("> [!WARNING]"))
                self.assertIn("Controversy Transparency Banner", banner)
                expected_quote = entry.get("summary") or entry["blocking_issues"][0]
                self.assertIn(expected_quote, banner)

    def test_format_review_human_banner_at_top_and_nit_prefix(self) -> None:
        review = {
            "verdict": "SHIP",
            "reviewer_model": "gemini-2.5-pro",
            "summary": "Minimal fix verified.",
            "caller_reachability": "verified",
            "niche_preconditions": [],
            "failure_mode_hits": [],
            "findings": [
                {"file": "src/a.py", "reason": "minor rename", "fix": "optional", "severity": "nit"},
                {"file": "src/b.py", "reason": "missing guard", "fix": "add check"},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            out_clean = format_review_human(review, "gemini", os.path.join(tmp, "r.json"), [], _verify_result())
        self.assertTrue(out_clean.startswith("no-slop-pr review: SHIP"))
        self.assertIn("  - [nit] src/a.py: minor rename -> optional", out_clean)
        self.assertIn("  - src/b.py: missing guard -> add check", out_clean)

        with tempfile.TemporaryDirectory() as tmp:
            out_banner = format_review_human(
                review,
                "gemini",
                os.path.join(tmp, "r.json"),
                [],
                _verify_result(),
                attempts=[{"round_num": 1, "score_total": 70, "effective_max": 100, "dissent_verbatim": "First draft was bloated."}],
            )
        self.assertTrue(out_banner.startswith("> [!WARNING]"))
        self.assertIn("First draft was bloated.", out_banner)
        self.assertLess(out_banner.index("Controversy Transparency Banner"), out_banner.index("no-slop-pr review: SHIP"))


if __name__ == "__main__":
    unittest.main()
