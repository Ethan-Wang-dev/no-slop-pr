"""Unit tests for lean cross-review receipt verification (`no-slop-pr verify`)."""

from __future__ import annotations

from dataclasses import replace
import datetime
import json
import subprocess
from types import SimpleNamespace
import unittest

from tests.helpers import FIXED_NOW, TempGitRepo, make_receipt

from no_slop_pr.config import build_config, profile_defaults
from no_slop_pr.verify import (
    STAGE_TIMESTAMP_FIELDS,
    _HEX_SHA_RE,
    add_unchecked_warnings,
    is_placeholder_model,
    receipt_template,
    verify_receipt,
)

SYNTH_DRAFT_PATH = "/Users" + "/devuser/private/notes.md"


def _codes(res) -> set[str]:
    return {f.code for f in res.errors}


class TestVerifyReceipt(unittest.TestCase):
    def _setup_clean(self, repo: TempGitRepo) -> str:
        repo.write("src/svc.py", "def parse(v): return v.strip()\n")
        repo.write("tests/test_svc.py", "def test_p():\n    assert parse(' a ') == 'a'\n")
        repo.commit("chore: init")
        repo.checkout_new("fix/empty")
        repo.write("src/svc.py", "def parse(v): return (v or '').strip()\n")
        repo.write("tests/test_svc.py", "def test_p():\n    assert parse(' a ') == 'a'\n    assert parse(None) == ''\n")
        return repo.commit("fix: handle None")

    def test_valid_ship_receipt_passes(self) -> None:
        with TempGitRepo() as repo:
            sha = self._setup_clean(repo)
            rcpt = repo.write_receipt(make_receipt(sha))
            res = verify_receipt(repo.root, rcpt, profile_defaults("oss-pr"), now_override=FIXED_NOW)
            self.assertTrue(res.passed, res.findings)
            self.assertIsNotNone(res.check_result)

    def test_verdict_sha_timestamps_evidence_and_tracked_receipt(self) -> None:
        with TempGitRepo() as repo:
            sha = self._setup_clean(repo)
            for verdict, code in (("DROP", "VERDICT_DROP"), ("FIX", "VERDICT_FIX")):
                rcpt = repo.write_receipt(make_receipt(sha, verdict=verdict), f"{verdict}.json")
                self.assertIn(code, _codes(verify_receipt(repo.root, rcpt, profile_defaults("oss-pr"), now_override=FIXED_NOW)))

            stale = (FIXED_NOW - datetime.timedelta(hours=7)).isoformat().replace("+00:00", "Z")
            future = (FIXED_NOW + datetime.timedelta(minutes=15)).isoformat().replace("+00:00", "Z")
            self.assertIn("STALE_RECEIPT", _codes(verify_receipt(repo.root, repo.write_receipt(make_receipt(sha, checked_at=stale), "s.json"), profile_defaults("oss-pr"), now_override=FIXED_NOW)))
            self.assertIn("FUTURE_TIMESTAMP", _codes(verify_receipt(repo.root, repo.write_receipt(make_receipt(sha, checked_at=future), "f.json"), profile_defaults("oss-pr"), now_override=FIXED_NOW)))

            bad = repo.write_receipt(make_receipt(sha, evidence_refs=["  "], typo_key=1), "bad.json")
            bad_codes = _codes(verify_receipt(repo.root, bad, profile_defaults("oss-pr"), now_override=FIXED_NOW))
            self.assertTrue({"MISSING_EVIDENCE_REFS", "UNKNOWN_RECEIPT_FIELDS"}.issubset(bad_codes))

            # Post-review commit invalidates HEAD SHA
            rcpt_old = repo.write_receipt(make_receipt(sha), "old.json")
            repo.write("src/svc.py", "def parse(v): return (v or '').strip().lower()\n")
            repo.commit("fix: post-review tweak")
            self.assertIn("HEAD_SHA_MISMATCH", _codes(verify_receipt(repo.root, rcpt_old, profile_defaults("oss-pr"), now_override=FIXED_NOW)))

            # Receipt tracked in git -> RECEIPT_TRACKED_IN_GIT
            tracked = repo.write("receipt.json", "{}")
            new_sha = repo.commit("chore: track receipt")
            with open(tracked, "w", encoding="utf-8") as fh:
                json.dump(make_receipt(new_sha), fh)
            self.assertIn("RECEIPT_TRACKED_IN_GIT", _codes(verify_receipt(repo.root, tracked, profile_defaults("oss-pr"), allow_dirty=True, now_override=FIXED_NOW)))

    def test_b4_always_on_model_family_and_suffix_normalization(self) -> None:
        with TempGitRepo() as repo:
            sha = self._setup_clean(repo)
            blocked_pairs = [
                ("claude-opus-5", "claude-opus-5[1m]", "SAME_REVIEWER_MODEL"),
                ("gpt-5", "gpt-5-2026-01-01", "SAME_REVIEWER_MODEL"),
                ("anthropic/claude-sonnet-4", "Claude_Sonnet_4", "SAME_REVIEWER_MODEL"),
                ("anthropic/claude-sonnet-5", "us.anthropic.claude-sonnet-5", "SAME_REVIEWER_MODEL"),
                ("claude-3.5", "claude-opus-5", "SAME_REVIEWER_MODEL_FAMILY"),
                ("anthropic/claude-opus-5", "eu.anthropic.claude-sonnet-5", "SAME_REVIEWER_MODEL_FAMILY"),
                ("anthropic.claude-3-5-sonnet", "fable-5", "SAME_REVIEWER_MODEL_FAMILY"),
                ("opus-5", "sonnet-5", "SAME_REVIEWER_MODEL_FAMILY"),
                ("gpt-4o", "o3-mini", "SAME_REVIEWER_MODEL_FAMILY"),
            ]
            for idx, (am, rm, expected) in enumerate(blocked_pairs):
                with self.subTest(author=am, reviewer=rm):
                    rcpt = repo.write_receipt(make_receipt(sha, author_model=am, reviewer_model=rm), f"m{idx}.json")
                    res = verify_receipt(repo.root, rcpt, profile_defaults("oss-pr"), now_override=FIXED_NOW)
                    self.assertFalse(res.passed)
                    self.assertIn(expected, _codes(res))

            # Cross-family passes
            ok = repo.write_receipt(make_receipt(sha, author_model="claude-opus-5[1m]", reviewer_model="gemini-2.5-pro"), "ok.json")
            self.assertTrue(verify_receipt(repo.root, ok, profile_defaults("oss-pr"), now_override=FIXED_NOW).passed)

    def test_placeholder_models_fail_distinct_reviewer_check(self) -> None:
        self.assertTrue(all(is_placeholder_model(m) for m in ("unspecified", " Unknown ", "N/A", "none", "NA", "null", "")))
        self.assertFalse(any(is_placeholder_model(m) for m in ("gpt-5", "unknown-model-7", None, 3)))
        cfg = profile_defaults("oss-pr")
        with TempGitRepo() as repo:
            sha = self._setup_clean(repo)
            cases = [
                ({"author_model": "unspecified"}, {"MISSING_AUTHOR_MODEL"}),
                ({"author_model": "Unknown"}, {"MISSING_AUTHOR_MODEL"}),
                ({"author_model": " n/a "}, {"MISSING_AUTHOR_MODEL"}),
                ({"reviewer_model": "unknown"}, {"MISSING_REVIEWER_MODEL"}),
                ({"author_model": "unspecified", "reviewer_model": "Unspecified"}, {"MISSING_AUTHOR_MODEL", "MISSING_REVIEWER_MODEL"}),
                ({"author_model": "none", "reviewer_model": ""}, {"MISSING_AUTHOR_MODEL", "INVALID_REVIEWER_MODEL"}),
                ({"author_model": "", "reviewer_model": "null"}, {"INVALID_AUTHOR_MODEL", "MISSING_REVIEWER_MODEL"}),
            ]
            model_codes = {"MISSING_AUTHOR_MODEL", "MISSING_REVIEWER_MODEL", "INVALID_AUTHOR_MODEL", "INVALID_REVIEWER_MODEL", "SAME_REVIEWER_MODEL", "SAME_REVIEWER_MODEL_FAMILY"}
            for idx, (overrides, expected) in enumerate(cases):
                with self.subTest(overrides=overrides):
                    rcpt = repo.write_receipt(make_receipt(sha, **overrides), f"p{idx}.json")
                    res = verify_receipt(repo.root, rcpt, cfg, skip_check=True, now_override=FIXED_NOW)
                    self.assertEqual(_codes(res) & model_codes, expected)

            # Distinct-model policy disabled: placeholders are not reported, but empty strings stay invalid
            off = replace(cfg, verify=replace(cfg.verify, require_distinct_reviewer_model=False))
            rcpt = repo.write_receipt(make_receipt(sha, author_model="unspecified", reviewer_model="unknown"), "off.json")
            self.assertTrue(verify_receipt(repo.root, rcpt, off, skip_check=True, now_override=FIXED_NOW).passed)
            rcpt = repo.write_receipt(make_receipt(sha, author_model=""), "off_empty.json")
            self.assertEqual(_codes(verify_receipt(repo.root, rcpt, off, skip_check=True, now_override=FIXED_NOW)), {"INVALID_AUTHOR_MODEL"})

    def test_b5_strict_github_issue_url_and_repo_requirement(self) -> None:
        with TempGitRepo() as repo:
            sha = self._setup_clean(repo)
            two_niche = ["flag --strict", "remote proxy"]

            bad_issues = [
                {"niche_preconditions": two_niche, "existing_issue_url": "https://example.com/x", "existing_issue_author": "bob", "repo": "org/repo"},
                {"niche_preconditions": two_niche, "existing_issue_url": "https://github.com/org/repo/issues/1", "existing_issue_author": "bob"},  # missing repo
                {"niche_preconditions": two_niche, "existing_issue_url": "https://www.github.com/org/repo/issues/1", "existing_issue_author": "bob", "repo": "org/repo"},
                {"niche_preconditions": two_niche, "existing_issue_url": "https://github.com/other/repo/issues/1", "existing_issue_author": "bob", "repo": "org/repo"},
                {"niche_preconditions": two_niche, "existing_issue_url": "https://github.com/org/repo/pull/9", "existing_issue_author": "bob", "repo": "org/repo"},
            ]
            for idx, overrides in enumerate(bad_issues):
                with self.subTest(case=idx, overrides=overrides):
                    rcpt = repo.write_receipt(make_receipt(sha, **overrides), f"bad_issue_{idx}.json")
                    res = verify_receipt(repo.root, rcpt, profile_defaults("oss-pr"), now_override=FIXED_NOW)
                    self.assertFalse(res.passed)
                    self.assertTrue({"INVALID_EXISTING_ISSUE", "COLD_PATH_PRECONDITIONS"}.issubset(_codes(res)))

            # Self-authored valid GitHub issue still fails cold-path cap
            self_rcpt = repo.write_receipt(
                make_receipt(sha, repo="org/repo", niche_preconditions=two_niche, existing_issue_url="https://github.com/org/repo/issues/42", existing_issue_author="contrib-a"),
                "self.json",
            )
            self.assertIn("COLD_PATH_PRECONDITIONS", _codes(verify_receipt(repo.root, self_rcpt, profile_defaults("oss-pr"), pr_author="contrib-a", now_override=FIXED_NOW)))

            # Valid third-party GitHub issue with matching repo passes
            good_rcpt = repo.write_receipt(
                make_receipt(sha, repo="org/repo", niche_preconditions=two_niche, existing_issue_url="https://github.com/org/repo/issues/42", existing_issue_author="ext-user"),
                "good.json",
            )
            self.assertTrue(verify_receipt(repo.root, good_rcpt, profile_defaults("oss-pr"), pr_author="contrib-a", now_override=FIXED_NOW).passed)

    def test_caller_reachability_and_ship_contradictions(self) -> None:
        cfg = profile_defaults("oss-pr")
        with TempGitRepo() as repo:
            sha = self._setup_clean(repo)
            cases = [
                ({"caller_reachability": "unreachable"}, {"UNREACHABLE_SHIP_CONTRADICTION"}),
                ({"failure_mode_hits": ["low_impact_churn", "correctness_bug"]}, {"BUG_HIT_SHIP_CONTRADICTION"}),
                ({"caller_reachability": "maybe"}, {"INVALID_CALLER_REACHABILITY"}),
                ({"caller_reachability": ["verified"]}, {"INVALID_CALLER_REACHABILITY"}),
                ({"caller_reachability": None}, {"INVALID_CALLER_REACHABILITY"}),
                ({"verdict": "FIX", "caller_reachability": "unreachable", "failure_mode_hits": ["correctness_bug"]}, {"VERDICT_FIX"}),
                ({"verdict": "DROP", "caller_reachability": "unreachable"}, {"VERDICT_DROP"}),
                ({"caller_reachability": "verified", "failure_mode_hits": ["correctness"]}, set()),
            ]
            for idx, (overrides, expected) in enumerate(cases):
                with self.subTest(overrides=overrides):
                    rcpt = repo.write_receipt(make_receipt(sha, **overrides), f"cr{idx}.json")
                    res = verify_receipt(repo.root, rcpt, cfg, skip_check=True, now_override=FIXED_NOW)
                    self.assertEqual((_codes(res), res.warnings), (expected, []))
            rcpt = repo.write_receipt(make_receipt(sha, caller_reachability="unverified"), "unverified.json")
            res = verify_receipt(repo.root, rcpt, cfg, skip_check=True, now_override=FIXED_NOW)
            self.assertTrue(res.passed, res.findings)
            self.assertEqual([f.code for f in res.warnings], ["CALLER_REACHABILITY_UNVERIFIED"])

    def test_sha256_repo_and_skip_check(self) -> None:
        self.assertTrue(bool(_HEX_SHA_RE.match("a" * 64)))
        self.assertTrue(bool(_HEX_SHA_RE.match("a" * 40)))
        self.assertFalse(bool(_HEX_SHA_RE.match("a" * 12)))

        # Test real SHA-256 git repository if host git supports --object-format=sha256
        probe = subprocess.run(["git", "init", "--help"], capture_output=True, text=True, check=False)
        if "object-format" in probe.stdout:
            with TempGitRepo(extra_init_args=("--object-format=sha256",)) as repo:
                sha = self._setup_clean(repo)
                self.assertEqual(len(sha), 64)
                rcpt = repo.write_receipt(make_receipt(sha))
                res = verify_receipt(repo.root, rcpt, profile_defaults("oss-pr"), now_override=FIXED_NOW)
                self.assertTrue(res.passed, res.findings)

        with TempGitRepo() as repo:
            repo.write("src/big.py", "x = 1\n")
            repo.commit("chore: init")
            repo.checkout_new("fix/big")
            repo.write("src/big.py", "\n".join(f"x_{i} = {i}" for i in range(50)) + "\n")
            sha = repo.commit("feat: big")
            draft = repo.write_external("draft.md", f"Path: {SYNTH_DRAFT_PATH}\n")
            rcpt = repo.write_receipt(make_receipt(sha))

            block_cfg = build_config({"profile": "oss-pr", "budget": {"enforce": "block"}})
            res = verify_receipt(repo.root, rcpt, block_cfg, draft_paths=[draft], now_override=FIXED_NOW)
            self.assertTrue({"PROD_NET_BUDGET_EXCEEDED", "LOCAL_PATH_LEAK"}.issubset(_codes(res)))
            self.assertIsNotNone(res.budget)
            self.assertEqual(res.budget, res.check_result.budget)

            skipped = verify_receipt(repo.root, rcpt, profile_defaults("oss-pr"), skip_check=True, now_override=FIXED_NOW)
            self.assertTrue(skipped.passed, skipped.findings)
            self.assertIsNone(skipped.check_result)


class TestV06OptionalReceiptFields(unittest.TestCase):
    def _setup_repo(self, repo: TempGitRepo) -> str:
        repo.write("src/svc.py", "def parse(v): return v.strip()\n")
        repo.commit("chore: init")
        repo.checkout_new("fix/v06")
        repo.write("src/svc.py", "def parse(v): return (v or '').strip()\n")
        return repo.commit("fix: handle None")

    def _ago(self, **delta) -> str:
        return (FIXED_NOW - datetime.timedelta(**delta)).isoformat().replace("+00:00", "Z")

    def _check_codes(self, repo: TempGitRepo, sha: str, cfg, name: str, **extra) -> set[str]:
        rcpt = repo.write_receipt(make_receipt(sha, **extra), f"{name}.json")
        return _codes(verify_receipt(repo.root, rcpt, cfg, skip_check=True, now_override=FIXED_NOW))

    def test_optional_session_ids(self) -> None:
        base_cfg = profile_defaults("oss-pr")
        req_cfg = replace(base_cfg, verify=replace(base_cfg.verify, require_distinct_session_ids=True))
        with TempGitRepo() as repo:
            sha = self._setup_repo(repo)
            self.assertEqual(self._check_codes(repo, sha, base_cfg, "legacy"), set())
            self.assertIn("MISSING_SESSION_IDS", self._check_codes(repo, sha, req_cfg, "missing"))
            self.assertIn(
                "NON_INDEPENDENT_SESSIONS",
                self._check_codes(repo, sha, base_cfg, "dup", session_ids={"stage15": "s-1", "stage4": "s-1"}),
            )
            self.assertEqual(
                self._check_codes(repo, sha, req_cfg, "ok", session_ids={"stage15": "s-1", "stage4": "s-2"}),
                set(),
            )
            for idx, bad in enumerate(("s-1", 5, {}, [], {"stage15": "", "stage4": "s-2"})):
                with self.subTest(bad=bad):
                    self.assertIn(
                        "INVALID_SESSION_IDS",
                        self._check_codes(repo, sha, base_cfg, f"inv_s_{idx}", session_ids=bad),
                    )

    def test_optional_stage_timestamps(self) -> None:
        base_cfg = profile_defaults("oss-pr")
        looser_cfg = replace(base_cfg, verify=replace(base_cfg.verify, max_dup_check_age_minutes=30.0))
        valid_ts = {
            "stage15_completed_at": self._ago(minutes=30),
            "stage4_completed_at": self._ago(minutes=10),
            "live_dup_checked_at": self._ago(minutes=2),
        }
        with TempGitRepo() as repo:
            sha = self._setup_repo(repo)
            self.assertEqual(self._check_codes(repo, sha, base_cfg, "ok", stage_timestamps=valid_ts), set())
            cases = {
                "ORDER_VIOLATION": {**valid_ts, "stage15_completed_at": self._ago(minutes=10), "stage4_completed_at": self._ago(minutes=30)},
                "STALE_DUP_CHECK": {**valid_ts, "live_dup_checked_at": self._ago(minutes=20)},
                "STALE_RECEIPT": {**valid_ts, "stage15_completed_at": self._ago(hours=7)},
                "INVALID_STAGE_TIMESTAMPS": {**valid_ts, "unknown_stage": self._ago(minutes=5)},
            }
            for code, stamps in cases.items():
                with self.subTest(code=code):
                    self.assertIn(code, self._check_codes(repo, sha, base_cfg, code.lower(), stage_timestamps=stamps))
            self.assertEqual(
                self._check_codes(repo, sha, looser_cfg, "loose", stage_timestamps=cases["STALE_DUP_CHECK"]),
                set(),
            )

    def test_optional_dup_calibration_and_audit_fields(self) -> None:
        base_cfg = profile_defaults("oss-pr")
        with TempGitRepo() as repo:
            sha = self._setup_repo(repo)
            self.assertEqual(self._check_codes(repo, sha, base_cfg, "dup0", live_dup_conflicts=0), set())
            self.assertIn("LIVE_DUP_CONFLICT", self._check_codes(repo, sha, base_cfg, "dup1", live_dup_conflicts=1))
            for idx, bad in enumerate((True, -1)):
                self.assertIn(
                    "INVALID_LIVE_DUP_CONFLICTS",
                    self._check_codes(repo, sha, base_cfg, f"dup_bad_{idx}", live_dup_conflicts=bad),
                )

            self.assertIn("MISSING_CALIBRATED_REASON", self._check_codes(repo, sha, base_cfg, "cal0", effective_max=90))
            self.assertIn(
                "MISSING_CALIBRATED_REASON",
                self._check_codes(repo, sha, base_cfg, "cal14", effective_max=90, calibrated_reason="x" * 14),
            )
            self.assertEqual(
                self._check_codes(repo, sha, base_cfg, "cal15", effective_max=90, calibrated_reason="x" * 15),
                set(),
            )
            for idx, bad in enumerate((True, -5, "90")):
                self.assertIn(
                    "INVALID_EFFECTIVE_MAX",
                    self._check_codes(repo, sha, base_cfg, f"eff_bad_{idx}", effective_max=bad),
                )

            self.assertEqual(
                self._check_codes(
                    repo, sha, base_cfg, "audit_ok",
                    audit_flags={"checked": True},
                    invariant_ledger=["inv1"],
                    reverse_edges_checked=6,
                ),
                set(),
            )
            self.assertEqual(self._check_codes(repo, sha, base_cfg, "inv_int", invariant_ledger=3), set())
            self.assertIn("INVALID_AUDIT_FLAGS", self._check_codes(repo, sha, base_cfg, "af_bad", audit_flags=[]))
            self.assertIn("INVALID_INVARIANT_LEDGER", self._check_codes(repo, sha, base_cfg, "il_bad", invariant_ledger=True))
            self.assertIn("INVALID_REVERSE_EDGES_CHECKED", self._check_codes(repo, sha, base_cfg, "re_bad", reverse_edges_checked=-1))

    def test_fix_and_fix_first_both_block_as_fix(self) -> None:
        base_cfg = profile_defaults("oss-pr")
        with TempGitRepo() as repo:
            sha = self._setup_repo(repo)
            for verdict in ("FIX", "FIX_FIRST"):
                with self.subTest(verdict=verdict):
                    codes = self._check_codes(repo, sha, base_cfg, f"v_{verdict}", verdict=verdict)
                    self.assertIn("VERDICT_FIX", codes)
                    self.assertNotIn("INVALID_VERDICT", codes)

    def test_unknown_verdicts_stay_invalid(self) -> None:
        base_cfg = profile_defaults("oss-pr")
        with TempGitRepo() as repo:
            sha = self._setup_repo(repo)
            for idx, verdict in enumerate(("MAYBE", "fix_first", "", None, ["FIX"])):
                with self.subTest(verdict=verdict):
                    codes = self._check_codes(repo, sha, base_cfg, f"inv_v_{idx}", verdict=verdict)
                    self.assertIn("INVALID_VERDICT", codes)

    def _filled_template(self, sha: str, *, fill_stages: bool) -> dict:
        now = FIXED_NOW.isoformat().replace("+00:00", "Z")
        tpl = receipt_template()
        tpl["head_sha"] = sha
        tpl["checked_at"] = now
        if fill_stages:
            tpl["stage_timestamps"] = dict.fromkeys(tpl["stage_timestamps"], now)
        return tpl

    def test_template_has_all_optional_v06_fields_and_round_trips(self) -> None:
        tpl = receipt_template()
        self.assertLessEqual(
            {
                "session_ids", "stage_timestamps", "live_dup_conflicts",
                "effective_max", "calibrated_reason", "audit_flags",
                "invariant_ledger", "reverse_edges_checked",
            },
            set(tpl),
        )
        self.assertEqual(set(tpl["stage_timestamps"]), set(STAGE_TIMESTAMP_FIELDS))
        base_cfg = profile_defaults("oss-pr")
        req_cfg = replace(base_cfg, verify=replace(base_cfg.verify, require_distinct_session_ids=True))
        with TempGitRepo() as repo:
            sha = self._setup_repo(repo)
            for distinct, cfg in ((False, base_cfg), (True, req_cfg)):
                with self.subTest(distinct=distinct):
                    rcpt = repo.write_receipt(self._filled_template(sha, fill_stages=True), f"tpl_{distinct}.json")
                    res = verify_receipt(repo.root, rcpt, cfg, skip_check=True, now_override=FIXED_NOW)
                    self.assertTrue(res.passed, res.findings)
                    self.assertEqual(res.findings, [])

            stale_rcpt = repo.write_receipt(self._filled_template(sha, fill_stages=False), "tpl_stale.json")
            stale_res = verify_receipt(repo.root, stale_rcpt, base_cfg, skip_check=True, now_override=FIXED_NOW)
            self.assertFalse(stale_res.passed)
            self.assertTrue({"STALE_RECEIPT", "STALE_DUP_CHECK"}.issubset(_codes(stale_res)))

    def test_direct_verify_reports_not_checked_without_cli_warnings(self) -> None:
        base_cfg = profile_defaults("oss-pr")
        with TempGitRepo() as repo:
            sha = self._setup_repo(repo)
            rcpt = repo.write_receipt(make_receipt(sha), "direct.json")
            res = verify_receipt(repo.root, rcpt, base_cfg, skip_check=False, now_override=FIXED_NOW)
            self.assertTrue(res.passed, res.findings)
            self.assertIsNotNone(res.ai_policy)
            self.assertEqual(res.ai_policy["disclosure_status"], "not_checked")
            self.assertEqual(res.check_result.ai_policy["disclosure_status"], "not_checked")
            self.assertTrue(
                {f.code for f in res.findings}.isdisjoint({"AI_POLICY_NOT_CHECKED", "REPRO_VERIFY_NOT_RUN"})
            )

            no_ai = verify_receipt(repo.root, rcpt, base_cfg, skip_check=False, ai_used=False, now_override=FIXED_NOW)
            self.assertTrue(no_ai.passed, no_ai.findings)
            self.assertEqual(no_ai.ai_policy["disclosure_status"], "not_required")


class TestUncheckedWarnings(unittest.TestCase):
    def _warning_codes(self, *, policy, ai_used, repro_ran) -> set[str]:
        res = SimpleNamespace(findings=[], ai_policy=policy)
        add_unchecked_warnings(res, ai_used=ai_used, repro_ran=repro_ran, receipt_path="r.json")
        return {f.code for f in res.findings}

    def test_matrix(self) -> None:
        ai, repro = "AI_POLICY_NOT_CHECKED", "REPRO_VERIFY_NOT_RUN"
        cases = [
            ({"ai_used": None}, None, False, {ai, repro}),
            ({"ai_used": None}, None, True, {ai}),
            ({"ai_used": False}, False, False, {repro}),
            ({"ai_used": False}, False, True, set()),
            ({"ai_used": True}, None, True, set()),
            (None, None, True, {ai}),
            (None, False, True, set()),
        ]
        for policy, ai_used, repro_ran, expected in cases:
            with self.subTest(policy=policy, ai_used=ai_used, repro_ran=repro_ran):
                self.assertEqual(self._warning_codes(policy=policy, ai_used=ai_used, repro_ran=repro_ran), expected)


if __name__ == "__main__":
    unittest.main()
