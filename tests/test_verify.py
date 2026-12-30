"""Unit tests for lean cross-review receipt verification (`no-slop-pr verify`)."""

from __future__ import annotations

import datetime
import os
import unittest

from tests.helpers import FIXED_NOW, TempGitRepo, make_receipt

from no_slop_pr.config import build_config, parse_minimal_yaml, profile_defaults
from no_slop_pr.verify import verify_receipt

SYNTH_DRAFT_PATH = "/Users" + "/devuser/private/notes.md"


def _codes(res) -> set[str]:
    return {f.code for f in res.errors}


class TestVerifyReceipt(unittest.TestCase):
    def _setup_clean_branch(self, repo: TempGitRepo) -> str:
        repo.write("src/service.py", "def parse(v):\n    return v.strip()\n")
        repo.write(
            "tests/test_service.py",
            "from src.service import parse\n\ndef test_parse():\n    assert parse(' a ') == 'a'\n",
        )
        repo.commit("chore: init")
        repo.checkout_new("fix/empty-input")
        repo.write("src/service.py", "def parse(v):\n    return (v or '').strip()\n")
        repo.write(
            "tests/test_service.py",
            "from src.service import parse\n\ndef test_parse():\n    assert parse(' a ') == 'a'\n    assert parse(None) == ''\n",
        )
        return repo.commit("fix: handle None input")

    def test_valid_ship_receipt_passes(self) -> None:
        with TempGitRepo() as repo:
            sha = self._setup_clean_branch(repo)
            rcpt = repo.write_receipt(make_receipt(sha))
            res = verify_receipt(
                repo.root, rcpt, profile_defaults("oss-pr"), now_override=FIXED_NOW
            )
            self.assertTrue(res.passed, res.findings)
            self.assertIsNotNone(res.check_result)
            self.assertTrue(res.check_result.passed)

    def test_drop_and_fix_verdicts_are_blocked(self) -> None:
        with TempGitRepo() as repo:
            sha = self._setup_clean_branch(repo)
            for verdict, expected_code in (("DROP", "VERDICT_DROP"), ("FIX", "VERDICT_FIX")):
                with self.subTest(verdict=verdict):
                    rcpt = repo.write_receipt(make_receipt(sha, verdict=verdict))
                    res = verify_receipt(
                        repo.root, rcpt, profile_defaults("oss-pr"), now_override=FIXED_NOW
                    )
                    self.assertFalse(res.passed)
                    self.assertIn(expected_code, _codes(res))

    def test_head_sha_mismatch_after_post_review_commit_is_blocked(self) -> None:
        with TempGitRepo() as repo:
            reviewed_sha = self._setup_clean_branch(repo)
            rcpt = repo.write_receipt(make_receipt(reviewed_sha))
            repo.write("src/service.py", "def parse(v):\n    return (v or '').strip().lower()\n")
            repo.commit("fix: quick tweak after review")

            res = verify_receipt(
                repo.root, rcpt, profile_defaults("oss-pr"), now_override=FIXED_NOW
            )
            self.assertFalse(res.passed)
            self.assertIn("HEAD_SHA_MISMATCH", _codes(res))

    def test_stale_and_future_timestamps_are_blocked(self) -> None:
        with TempGitRepo() as repo:
            sha = self._setup_clean_branch(repo)

            stale_ts = (FIXED_NOW - datetime.timedelta(hours=7)).isoformat().replace("+00:00", "Z")
            rcpt_stale = repo.write_receipt(make_receipt(sha, checked_at=stale_ts), "stale.json")
            res_stale = verify_receipt(
                repo.root, rcpt_stale, profile_defaults("oss-pr"), now_override=FIXED_NOW
            )
            self.assertFalse(res_stale.passed)
            self.assertIn("STALE_RECEIPT", _codes(res_stale))

            future_ts = (FIXED_NOW + datetime.timedelta(minutes=15)).isoformat().replace("+00:00", "Z")
            rcpt_fut = repo.write_receipt(make_receipt(sha, checked_at=future_ts), "future.json")
            res_fut = verify_receipt(
                repo.root, rcpt_fut, profile_defaults("oss-pr"), now_override=FIXED_NOW
            )
            self.assertFalse(res_fut.passed)
            self.assertIn("FUTURE_TIMESTAMP", _codes(res_fut))

    def test_same_model_and_optional_family_normalization(self) -> None:
        with TempGitRepo() as repo:
            sha = self._setup_clean_branch(repo)

            # Same model with different case/separators/provider prefix
            rcpt_same = repo.write_receipt(
                make_receipt(
                    sha,
                    author_model="anthropic/claude-sonnet-4",
                    reviewer_model="Claude_Sonnet_4",
                ),
                "same.json",
            )
            res_same = verify_receipt(
                repo.root, rcpt_same, profile_defaults("oss-pr"), now_override=FIXED_NOW
            )
            self.assertFalse(res_same.passed)
            self.assertIn("SAME_REVIEWER_MODEL", _codes(res_same))

            # Same family, different tier: allowed by default, blocked when normalize_model_family=true
            rcpt_fam = repo.write_receipt(
                make_receipt(
                    sha,
                    author_model="claude-sonnet-4",
                    reviewer_model="claude-opus-4",
                ),
                "fam.json",
            )
            default_res = verify_receipt(
                repo.root, rcpt_fam, profile_defaults("oss-pr"), now_override=FIXED_NOW
            )
            self.assertTrue(default_res.passed, default_res.findings)

            fam_cfg = build_config(
                parse_minimal_yaml("profile: oss-pr\nverify:\n  normalize_model_family: true\n")
            )
            fam_res = verify_receipt(
                repo.root, rcpt_fam, fam_cfg, now_override=FIXED_NOW
            )
            self.assertFalse(fam_res.passed)
            self.assertIn("SAME_REVIEWER_MODEL_FAMILY", _codes(fam_res))

            # Distinct families pass strict family check
            rcpt_cross = repo.write_receipt(
                make_receipt(
                    sha,
                    author_model="claude-opus-4",
                    reviewer_model="gemini-2.5-pro",
                ),
                "cross.json",
            )
            cross_res = verify_receipt(
                repo.root, rcpt_cross, fam_cfg, now_override=FIXED_NOW
            )
            self.assertTrue(cross_res.passed, cross_res.findings)

    def test_cold_multi_precondition_cap_vs_third_party_issue(self) -> None:
        with TempGitRepo() as repo:
            sha = self._setup_clean_branch(repo)
            two_niche = ["non-default flag --strict", "remote proxy enabled"]

            # 2 niche preconditions without issue -> blocked
            rcpt_cold = repo.write_receipt(
                make_receipt(sha, niche_preconditions=two_niche), "cold.json"
            )
            res_cold = verify_receipt(
                repo.root, rcpt_cold, profile_defaults("oss-pr"), now_override=FIXED_NOW
            )
            self.assertFalse(res_cold.passed)
            self.assertIn("COLD_PATH_PRECONDITIONS", _codes(res_cold))

            # 2 niche preconditions with self-authored issue -> still blocked
            rcpt_self = repo.write_receipt(
                make_receipt(
                    sha,
                    niche_preconditions=two_niche,
                    existing_issue_url="https://github.com/org/repo/issues/42",
                    existing_issue_author="contrib-a",
                ),
                "self_issue.json",
            )
            res_self = verify_receipt(
                repo.root,
                rcpt_self,
                profile_defaults("oss-pr"),
                pr_author="contrib-a",
                now_override=FIXED_NOW,
            )
            self.assertFalse(res_self.passed)
            self.assertIn("COLD_PATH_PRECONDITIONS", _codes(res_self))

            # 2 niche preconditions with third-party issue -> passes
            rcpt_third = repo.write_receipt(
                make_receipt(
                    sha,
                    repo="org/repo",
                    niche_preconditions=two_niche,
                    existing_issue_url="https://github.com/org/repo/issues/42",
                    existing_issue_author="external-user",
                ),
                "third_party.json",
            )
            res_third = verify_receipt(
                repo.root,
                rcpt_third,
                profile_defaults("oss-pr"),
                pr_author="contrib-a",
                now_override=FIXED_NOW,
            )
            self.assertTrue(res_third.passed, res_third.findings)

            # 0 niche preconditions with self-filed issue -> passes cleanly
            rcpt_normal = repo.write_receipt(
                make_receipt(
                    sha,
                    niche_preconditions=[],
                    existing_issue_url="https://github.com/org/repo/issues/99",
                    existing_issue_author="contrib-a",
                ),
                "normal_self.json",
            )
            res_normal = verify_receipt(
                repo.root,
                rcpt_normal,
                profile_defaults("oss-pr"),
                pr_author="contrib-a",
                now_override=FIXED_NOW,
            )
            self.assertTrue(res_normal.passed, res_normal.findings)

    def test_missing_evidence_same_session_and_tracked_receipt(self) -> None:
        with TempGitRepo() as repo:
            sha = self._setup_clean_branch(repo)

            rcpt_bad = repo.write_receipt(
                make_receipt(
                    sha,
                    evidence_refs=["   "],
                    author_session_id="sess-123",
                    reviewer_session_id="sess-123",
                    typo_field="oops",
                ),
                "bad.json",
            )
            res_bad = verify_receipt(
                repo.root, rcpt_bad, profile_defaults("oss-pr"), now_override=FIXED_NOW
            )
            self.assertFalse(res_bad.passed)
            codes = _codes(res_bad)
            self.assertIn("MISSING_EVIDENCE_REFS", codes)
            self.assertIn("SAME_SESSION_ID", codes)
            self.assertIn("UNKNOWN_RECEIPT_FIELDS", codes)

            # Receipt committed inside git repository -> RECEIPT_TRACKED_IN_GIT
            tracked_path = repo.write("receipt.json", "{}")
            repo.commit("chore: accidentally track receipt")
            new_sha = repo.head_sha()
            with open(tracked_path, "w", encoding="utf-8") as fh:
                import json

                json.dump(make_receipt(new_sha), fh)
            res_tracked = verify_receipt(
                repo.root,
                tracked_path,
                profile_defaults("oss-pr"),
                allow_dirty=True,
                now_override=FIXED_NOW,
            )
            self.assertFalse(res_tracked.passed)
            self.assertIn("RECEIPT_TRACKED_IN_GIT", _codes(res_tracked))

    def test_verify_runs_check_by_default_and_honors_skip_check(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/big.py", "x = 1\n")
            repo.commit("chore: init")
            repo.checkout_new("fix/bloated")
            repo.write("src/big.py", "\n".join(f"x_{i} = {i}" for i in range(50)) + "\n")
            sha = repo.commit("feat: bloated change")

            draft = repo.write_external("draft.md", f"Path: {SYNTH_DRAFT_PATH}\n")
            rcpt = repo.write_receipt(make_receipt(sha, draft_files=[draft]))

            res = verify_receipt(
                repo.root, rcpt, profile_defaults("oss-pr"), now_override=FIXED_NOW
            )
            self.assertFalse(res.passed)
            self.assertIn("PROD_NET_BUDGET_EXCEEDED", _codes(res))
            self.assertIn("LOCAL_PATH_LEAK", _codes(res))

            skipped = verify_receipt(
                repo.root,
                rcpt,
                profile_defaults("oss-pr"),
                skip_check=True,
                now_override=FIXED_NOW,
            )
            self.assertTrue(skipped.passed, skipped.findings)
            self.assertIsNone(skipped.check_result)


if __name__ == "__main__":
    unittest.main()
