"""Zero-network unit tests for Slice 3: L1/L2 Auto-Routing, Angle B Maintainer Audit & Tiered Escalation."""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from typing import Any

from tests.helpers import FakeAgentBin, TempGitRepo

from no_slop_pr.cli import main
from no_slop_pr.commands.review import build_angle_b_prompt, parse_angle_b_output
from no_slop_pr.pipeline import (
    ANGLE_B_MIN_SCORE_L1,
    ANGLE_B_MIN_SCORE_L2,
    DEFAULT_HANDOFF_MAX_BYTES,
    load_state,
    resolve_review_lane,
    split_cache_stable_prompt,
    verify_angle_b_receipt,
)
from no_slop_pr.prompts import ANGLE_B_MAINTAINER_PROMPT


def _write_exec(path: str, code: str) -> str:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f"#!{sys.executable}\n{code}")
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
    return path


def _process_termination_state(pid: int) -> str:
    try:
        os.kill(pid, 0)
    except OSError as exc:
        return "reaped" if exc.errno == errno.ESRCH else "alive"
    try:
        res = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
        stat_text = res.stdout.strip()
        if not stat_text:
            return "reaped"
        if stat_text.startswith("Z"):
            return "zombie"
    except OSError:
        pass
    return "alive"


def _triage_json(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "verdict": "GO",
        "reviewer_model": "gemini-2.5-pro",
        "summary": "Reachable defect verified on HEAD.",
        "caller_reachability": "verified",
        "complexity_tier": "L1",
        "niche_preconditions": [],
        "risk_flags": [],
        "minimal_fix_plan": "Minimal origin fix with deterministic unit test.",
        "evidence_refs": ["src/svc.py:1"],
    }
    data.update(overrides)
    return data


def _review_a_json(verdict: str = "SHIP", **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "verdict": verdict,
        "reviewer_model": "gemini-2.5-pro",
        "summary": "Minimal root-cause fix verified." if verdict == "SHIP" else "Issue found.",
        "caller_reachability": "verified",
        "niche_preconditions": [],
        "failure_mode_hits": [] if verdict == "SHIP" else ["over_engineered_fix"],
        "findings": [] if verdict == "SHIP" else [{"file": "src/svc.py", "reason": "extra helper", "fix": "inline it"}],
        "evidence_refs": ["tests/test_svc.py"],
    }
    data.update(overrides)
    return data


def _scores_for_total(total: int) -> dict[str, int]:
    rem = max(0, min(100, total))
    out: dict[str, int] = {}
    for key, cap in (("signal", 20), ("scope_correctness", 20), ("verification", 25), ("risk_honesty", 15), ("readability", 20)):
        take = min(rem, cap)
        out[key] = take
        rem -= take
    return out


def _angle_b_json(verdict: str = "APPROVE", score_total: int = 94, **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "verdict": verdict,
        "scores": _scores_for_total(score_total),
        "score_total": score_total,
        "vetoes": [],
        "blocking_issues": [],
        "subtraction_suggestions": [],
        "summary": "Clean minimal fix passes strict maintainer audit." if verdict == "APPROVE" else "Needs changes.",
    }
    data.update(overrides)
    return data


class TestResolveReviewLaneAndVerifyAngleB(unittest.TestCase):
    def test_resolve_review_lane_auto_l1_and_all_l2_triggers_and_overrides(self) -> None:
        # Clean L1 stays fast
        lane, tier, reason = resolve_review_lane(
            "auto", prod_net=12, prod_added=15, prod_files=["src/svc.py"], triage_tier="L1"
        )
        self.assertEqual((lane, tier), ("fast", "L1"))
        self.assertIn("auto L1", reason)

        # Lookalike non-sensitive paths stay L1
        lane_la, tier_la, _ = resolve_review_lane(
            "auto", prod_net=5, prod_added=6, prod_files=["src/author.py", "src/block_clock.py"], triage_tier=None
        )
        self.assertEqual((lane_la, tier_la), ("fast", "L1"))

        # Trigger 1: prod_net > 35 or prod_added > 65
        self.assertEqual(
            resolve_review_lane("auto", prod_net=36, prod_added=40, prod_files=["src/svc.py"], triage_tier="L1")[:2],
            ("dual", "L2"),
        )
        self.assertEqual(
            resolve_review_lane("auto", prod_net=10, prod_added=66, prod_files=["src/svc.py"], triage_tier="L1")[:2],
            ("dual", "L2"),
        )

        # Trigger 2: triage_tier == "L2"
        self.assertEqual(
            resolve_review_lane("auto", prod_net=2, prod_added=3, prod_files=["src/svc.py"], triage_tier="L2")[:2],
            ("dual", "L2"),
        )

        # Trigger 3: >= 3 prod files
        self.assertEqual(
            resolve_review_lane(
                "auto", prod_net=3, prod_added=3, prod_files=["src/a.py", "src/b.py", "src/c.py"], triage_tier="L1"
            )[:2],
            ("dual", "L2"),
        )

        # Trigger 4: all 12 high-risk security/state-machine keywords
        for path in (
            "src/auth/login.py",
            "src/security/policy.py",
            "src/app/permissions.py",
            "src/crypto/hash.py",
            "src/token_store.py",
            "src/user_session.py",
            "db/migrations/001_init.py",
            "src/pipeline/state.py",
            "src/file_lock.py",
            "src/concurrency/pool.py",
            "src/scheduler/cron.py",
            "src/workflow/engine.py",
        ):
            with self.subTest(path=path):
                lane_r, tier_r, reason_r = resolve_review_lane(
                    "auto", prod_net=2, prod_added=2, prod_files=[path], triage_tier="L1"
                )
                self.assertEqual((lane_r, tier_r), ("dual", "L2"))
                self.assertIn("high-risk", reason_r)

        # Explicit overrides
        self.assertEqual(
            resolve_review_lane("fast", prod_net=50, prod_added=60, prod_files=["src/auth/token.py"], triage_tier="L2"),
            ("fast", "L2", "forced fast"),
        )
        self.assertEqual(
            resolve_review_lane("dual", prod_net=2, prod_added=2, prod_files=["src/svc.py"], triage_tier="L1"),
            ("dual", "L1", "forced dual"),
        )

        with self.assertRaises(ValueError):
            resolve_review_lane("invalid", prod_net=1, prod_added=1, prod_files=["src/svc.py"], triage_tier="L1")

    def test_verify_angle_b_receipt_thresholds_contradictions_drop_and_model_guards(self) -> None:
        head = "a" * 40
        with tempfile.TemporaryDirectory(prefix="no-slop-pr-ab-rcpt-") as tmp:
            def _write(name: str, payload: Any) -> str:
                p = os.path.join(tmp, name)
                with open(p, "w", encoding="utf-8") as fh:
                    if isinstance(payload, str):
                        fh.write(payload)
                    else:
                        json.dump(payload, fh)
                return p

            base_ok = {
                "head_sha": head,
                "base_ref": "b" * 40,
                "author_model": "claude-opus-5",
                "reviewer_model": "gemini-2.5-pro",
                "effective_tier": "L2",
                **_angle_b_json("APPROVE", 90),
            }

            # Valid L2 threshold boundary (90 passes, 89 rejected even if APPROVE)
            ok_l2 = verify_angle_b_receipt(
                _write("ok_l2.json", base_ok), live_head=head, author_model="claude-opus-5", effective_tier="L2"
            )
            self.assertTrue(ok_l2.passed)
            self.assertFalse(ok_l2.dropped)
            self.assertEqual(ok_l2.min_score, ANGLE_B_MIN_SCORE_L2)

            low_l2 = verify_angle_b_receipt(
                _write("low_l2.json", {**base_ok, "scores": _scores_for_total(82), "score_total": 82}),
                live_head=head,
                author_model="claude-opus-5",
                effective_tier="L2",
            )
            self.assertFalse(low_l2.passed)
            self.assertFalse(low_l2.dropped)
            self.assertTrue(any("ANGLE_B_SCORE_BELOW_THRESHOLD" in e for e in low_l2.errors))

            # Forced dual on L1: 85 passes, 84 rejected
            base_l1 = {**base_ok, "effective_tier": "L1", "scores": _scores_for_total(85), "score_total": 85}
            ok_l1 = verify_angle_b_receipt(
                _write("ok_l1.json", base_l1), live_head=head, author_model="claude-opus-5", effective_tier="L1"
            )
            self.assertTrue(ok_l1.passed)
            self.assertEqual(ok_l1.min_score, ANGLE_B_MIN_SCORE_L1)

            low_l1 = verify_angle_b_receipt(
                _write("low_l1.json", {**base_l1, "scores": _scores_for_total(84), "score_total": 84}),
                live_head=head,
                author_model="claude-opus-5",
                effective_tier="L1",
            )
            self.assertFalse(low_l1.passed)

            # Receipt marked effective_tier="L2" cannot be downgraded to L1 min_score=85
            no_downgrade = verify_angle_b_receipt(
                _write("nodown.json", {**base_ok, "scores": _scores_for_total(87), "score_total": 87, "effective_tier": "L2"}),
                live_head=head,
                author_model="claude-opus-5",
                effective_tier="L1",
            )
            self.assertFalse(no_downgrade.passed)
            self.assertEqual(no_downgrade.min_score, ANGLE_B_MIN_SCORE_L2)

            # Contradiction guards: APPROVE with non-empty vetoes or blocking_issues is rejected
            vetoed = verify_angle_b_receipt(
                _write("veto.json", {**base_ok, "scores": _scores_for_total(96), "score_total": 96, "vetoes": ["Veto 2: breaks symlink setup"]}),
                live_head=head,
                author_model="claude-opus-5",
                effective_tier="L2",
            )
            self.assertFalse(vetoed.passed)
            self.assertTrue(any("ANGLE_B_VETO" in e for e in vetoed.errors))

            blocked = verify_angle_b_receipt(
                _write("blocked.json", {**base_ok, "scores": _scores_for_total(95), "score_total": 95, "blocking_issues": ["Remove dead helper"]}),
                live_head=head,
                author_model="claude-opus-5",
                effective_tier="L2",
            )
            self.assertFalse(blocked.passed)
            self.assertTrue(any("ANGLE_B_BLOCKING_ISSUES" in e for e in blocked.errors))

            # DROP returns dropped=True and passed=False
            dropped = verify_angle_b_receipt(
                _write("drop.json", {**base_ok, "verdict": "DROP", "scores": _scores_for_total(20), "score_total": 20, "summary": "Unreachable path."}),
                live_head=head,
                author_model="claude-opus-5",
                effective_tier="L2",
            )
            self.assertFalse(dropped.passed)
            self.assertTrue(dropped.dropped)
            self.assertTrue(any("ANGLE_B_DROP" in e for e in dropped.errors))

            # Same model family fails unless allow_same_model=True
            same_fam = verify_angle_b_receipt(
                _write("same_fam.json", {**base_ok, "reviewer_model": "claude-sonnet-4"}),
                live_head=head,
                author_model="claude-opus-5",
                effective_tier="L2",
            )
            self.assertFalse(same_fam.passed)
            self.assertTrue(any("SAME_REVIEWER_MODEL_FAMILY" in e for e in same_fam.errors))

            same_fam_allowed = verify_angle_b_receipt(
                os.path.join(tmp, "same_fam.json"),
                live_head=head,
                author_model="claude-opus-5",
                effective_tier="L2",
                allow_same_model=True,
            )
            self.assertTrue(same_fam_allowed.passed)

            # Stale head_sha, bool score, corrupt JSON, missing file
            stale = verify_angle_b_receipt(
                _write("stale.json", {**base_ok, "head_sha": "c" * 40, "verdict": "DROP"}),
                live_head=head,
                author_model="claude-opus-5",
                effective_tier="L2",
            )
            self.assertFalse(stale.passed)
            self.assertFalse(stale.dropped)  # stale receipt does not drop live commit
            self.assertTrue(any("HEAD_SHA_MISMATCH" in e for e in stale.errors))

            bool_score = verify_angle_b_receipt(
                _write("bool_score.json", {**base_ok, "scores": {**_scores_for_total(92), "signal": True}}),
                live_head=head,
                author_model="claude-opus-5",
                effective_tier="L2",
            )
            self.assertFalse(bool_score.passed)
            self.assertTrue(any("ANGLE_B_INVALID_SCORE" in e for e in bool_score.errors))

            # Anti-inflation: spoofed score_total=99 ignored when sub-scores sum to 72
            spoofed = verify_angle_b_receipt(
                _write("spoofed.json", {**base_ok, "scores": _scores_for_total(72), "score_total": 99}),
                live_head=head,
                author_model="claude-opus-5",
                effective_tier="L2",
            )
            self.assertFalse(spoofed.passed)
            self.assertEqual(spoofed.score_total, 72)
            self.assertTrue(any("72/100" in e for e in spoofed.errors))

            # effective_max=90 calibration: requires calibrated_reason >= 15 and verification <= 15
            cal_scores_82 = {"signal": 20, "scope_correctness": 20, "verification": 15, "risk_honesty": 15, "readability": 12}
            cal_scores_81 = {**cal_scores_82, "readability": 11}
            cal_scores_86 = {**cal_scores_82, "readability": 16}
            cal_scores_85 = {**cal_scores_82, "readability": 15}
            reason_ok = "External closed-source CLI binary unavailable on this host."
            cal_short = verify_angle_b_receipt(
                _write("cal_short.json", {**base_ok, "scores": cal_scores_86, "effective_max": 90, "calibrated_reason": "too short"}),
                live_head=head, author_model="claude-opus-5", effective_tier="L2",
            )
            self.assertFalse(cal_short.passed)
            self.assertTrue(any("ANGLE_B_MISSING_CALIBRATED_REASON" in e for e in cal_short.errors))

            cal_inflate = verify_angle_b_receipt(
                _write("cal_inf.json", {**base_ok, "scores": {**cal_scores_86, "verification": 16}, "effective_max": 90, "calibrated_reason": reason_ok}),
                live_head=head, author_model="claude-opus-5", effective_tier="L2",
            )
            self.assertFalse(cal_inflate.passed)
            self.assertTrue(any("ANGLE_B_CALIBRATION_INFLATION" in e for e in cal_inflate.errors))

            cal_l1_ok = verify_angle_b_receipt(
                _write("cal_l1_ok.json", {**base_l1, "scores": cal_scores_82, "effective_max": 90, "calibrated_reason": reason_ok}),
                live_head=head, author_model="claude-opus-5", effective_tier="L1",
            )
            self.assertTrue(cal_l1_ok.passed)
            self.assertEqual((cal_l1_ok.score_total, cal_l1_ok.effective_max, cal_l1_ok.min_score), (82, 90, 82))
            self.assertFalse(verify_angle_b_receipt(
                _write("cal_l1_lo.json", {**base_l1, "scores": cal_scores_81, "effective_max": 90, "calibrated_reason": reason_ok}),
                live_head=head, author_model="claude-opus-5", effective_tier="L1",
            ).passed)

            cal_l2_ok = verify_angle_b_receipt(
                _write("cal_l2_ok.json", {**base_ok, "scores": cal_scores_86, "effective_max": 90, "calibrated_reason": reason_ok}),
                live_head=head, author_model="claude-opus-5", effective_tier="L2",
            )
            self.assertTrue(cal_l2_ok.passed)
            self.assertEqual((cal_l2_ok.score_total, cal_l2_ok.effective_max, cal_l2_ok.min_score), (86, 90, 86))
            self.assertFalse(verify_angle_b_receipt(
                _write("cal_l2_lo.json", {**base_ok, "scores": cal_scores_85, "effective_max": 90, "calibrated_reason": reason_ok}),
                live_head=head, author_model="claude-opus-5", effective_tier="L2",
            ).passed)

            # readability: null -> effective_max=80 (L1 >= 68, L2 >= 72) and effective_max=70 (L1 >= 64, L2 >= 67)
            null_80_l1 = {"signal": 18, "scope_correctness": 18, "verification": 20, "risk_honesty": 12, "readability": None}  # 68
            null_80_l2 = {"signal": 18, "scope_correctness": 18, "verification": 22, "risk_honesty": 14, "readability": None}  # 72
            self.assertTrue(verify_angle_b_receipt(
                _write("n80_l1_ok.json", {**base_l1, "scores": null_80_l1, "effective_max": 80}),
                live_head=head, author_model="claude-opus-5", effective_tier="L1",
            ).passed)
            self.assertFalse(verify_angle_b_receipt(
                _write("n80_l1_lo.json", {**base_l1, "scores": {**null_80_l1, "signal": 17}, "effective_max": 80}),
                live_head=head, author_model="claude-opus-5", effective_tier="L1",
            ).passed)
            self.assertTrue(verify_angle_b_receipt(
                _write("n80_l2_ok.json", {**base_ok, "scores": null_80_l2, "effective_max": 80}),
                live_head=head, author_model="claude-opus-5", effective_tier="L2",
            ).passed)
            self.assertFalse(verify_angle_b_receipt(
                _write("n80_l2_lo.json", {**base_ok, "scores": {**null_80_l2, "signal": 17}, "effective_max": 80}),
                live_head=head, author_model="claude-opus-5", effective_tier="L2",
            ).passed)

            null_70_l1 = {"signal": 18, "scope_correctness": 18, "verification": 15, "risk_honesty": 13, "readability": None}  # 64
            null_70_l2 = {"signal": 19, "scope_correctness": 19, "verification": 15, "risk_honesty": 14, "readability": None}  # 67
            self.assertTrue(verify_angle_b_receipt(
                _write("n70_l1_ok.json", {**base_l1, "scores": null_70_l1, "effective_max": 70, "calibrated_reason": reason_ok}),
                live_head=head, author_model="claude-opus-5", effective_tier="L1",
            ).passed)
            self.assertFalse(verify_angle_b_receipt(
                _write("n70_l1_lo.json", {**base_l1, "scores": {**null_70_l1, "signal": 17}, "effective_max": 70, "calibrated_reason": reason_ok}),
                live_head=head, author_model="claude-opus-5", effective_tier="L1",
            ).passed)
            self.assertTrue(verify_angle_b_receipt(
                _write("n70_l2_ok.json", {**base_ok, "scores": null_70_l2, "effective_max": 70, "calibrated_reason": reason_ok}),
                live_head=head, author_model="claude-opus-5", effective_tier="L2",
            ).passed)
            self.assertFalse(verify_angle_b_receipt(
                _write("n70_l2_lo.json", {**base_ok, "scores": {**null_70_l2, "signal": 18}, "effective_max": 70, "calibrated_reason": reason_ok}),
                live_head=head, author_model="claude-opus-5", effective_tier="L2",
            ).passed)

            # feature tier maps to L2 floor (90), never L1 (85)
            feat_lo = verify_angle_b_receipt(
                _write("feat_lo.json", {**base_ok, "effective_tier": "feature", "scores": _scores_for_total(87)}),
                live_head=head, author_model="claude-opus-5", effective_tier="feature",
            )
            self.assertFalse(feat_lo.passed)
            self.assertEqual(feat_lo.min_score, ANGLE_B_MIN_SCORE_L2)

            # nits are advisory and never block APPROVE
            nits_ok = verify_angle_b_receipt(
                _write("nits_ok.json", {**base_ok, "nits": ["Minor wording tweak in docstring"]}),
                live_head=head, author_model="claude-opus-5", effective_tier="L2",
            )
            self.assertTrue(nits_ok.passed)
            self.assertEqual(nits_ok.nits, ("Minor wording tweak in docstring",))

            corrupt = verify_angle_b_receipt(_write("corrupt.json", "{not-json"), live_head=head, author_model="claude-opus-5")
            self.assertFalse(corrupt.passed)
            missing = verify_angle_b_receipt(os.path.join(tmp, "nope.json"), live_head=head, author_model="claude-opus-5")
            self.assertFalse(missing.passed)

    def test_angle_b_prompt_cache_stable_prefix_and_parser(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/svc.py", "def parse(v):\n    return v.strip()\n")
            base_sha = repo.commit("chore: init")
            repo.checkout_new("fix/parse")
            repo.write("src/svc.py", "def parse(v):\n    return (v or '').strip()\n")
            head1 = repo.commit("fix: handle None in parse")

            p1 = build_angle_b_prompt(
                repo.root, base_sha, "HEAD", head1, handoff_json='{"from_stage":"fix"}', effective_tier="L2"
            )
            repo.write("src/svc.py", "def parse(v):\n    return '' if v is None else v.strip()\n")
            head2 = repo.commit("fix: simplify None guard")
            p2 = build_angle_b_prompt(
                repo.root, base_sha, "HEAD", head2, handoff_json='{"from_stage":"fix","round_num":2}', effective_tier="L2"
            )
            prefix1, tail1 = split_cache_stable_prompt(p1)
            prefix2, tail2 = split_cache_stable_prompt(p2)
            self.assertEqual(prefix1, ANGLE_B_MAINTAINER_PROMPT)
            self.assertEqual(prefix1, prefix2)
            self.assertNotEqual(tail1, tail2)
            self.assertIn("required_min_score=90/100", tail1)
            self.assertIn('{"from_stage":"fix"}', tail1)

        parsed = parse_angle_b_output(json.dumps({"type": "result", "result": json.dumps(_angle_b_json("APPROVE", 93))}))
        self.assertEqual(parsed["verdict"], "APPROVE")
        self.assertEqual(parsed["score_total"], 93)


class TestSlice3DualReviewAndTieredEscalation(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = TempGitRepo()
        self.addCleanup(self.repo.__exit__, None, None, None)
        self.repo.write("src/__init__.py", "")
        self.repo.write("src/svc.py", "def parse(v):\n    return v.strip()\n")
        self.repo.write("src/auth/__init__.py", "")
        self.repo.write("src/auth/token.py", "def normalize_token(tok):\n    return tok.strip()\n")
        self.repo.write("src/mod_a.py", "A = 1\n")
        self.repo.write("src/mod_b.py", "B = 2\n")
        self.repo.write("src/mod_c.py", "C = 3\n")
        self.repo.write(
            "tests/test_svc.py",
            "import unittest\nfrom src.svc import parse\n\nclass TestSvc(unittest.TestCase):\n    def test_basic(self):\n        self.assertEqual(parse(' a '), 'a')\n",
        )
        self.base_sha = self.repo.commit("chore: init")
        self.brief_path = self.repo.write_external(
            "brief.md",
            "# Handle None in parse\n\nCalling parse(None) in src/svc.py raises AttributeError instead of returning empty string.\n",
        )
        self.agents = FakeAgentBin(prefix="no-slop-pr-s3-bin-")
        self.addCleanup(self.agents.close)

    def _run_cli(self, *extra: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["run", "--repo", self.repo.root, "--base", "main", *extra])
        return code, out.getvalue(), err.getvalue()

    def _read_jsonl(self, path: str) -> list[dict[str, Any]]:
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def _make_reviewer(
        self,
        name: str,
        *,
        triage_tier: str = "L1",
        review_a_responses: list[dict[str, Any]] | None = None,
        angle_b_responses: list[dict[str, Any]] | None = None,
        angle_b_usage_tokens: int = 200,
    ) -> tuple[str, str]:
        log_path = os.path.join(self.agents.path, f"{name}-calls.jsonl")
        a_idx_path = os.path.join(self.agents.path, f"{name}-a-idx.txt")
        b_idx_path = os.path.join(self.agents.path, f"{name}-b-idx.txt")
        triage_data = _triage_json(complexity_tier=triage_tier)
        rev_a_list = review_a_responses or [_review_a_json("SHIP")]
        rev_b_list = angle_b_responses or [_angle_b_json("APPROVE", 94)]
        script = _write_exec(
            os.path.join(self.agents.path, name),
            f"""
import json, os, sys
prompt = sys.stdin.read()
if "=== BEGIN CANDIDATE ===" in prompt:
    kind = "triage"
elif "subtraction_suggestions" in prompt:
    kind = "angle_b"
else:
    kind = "review"
with open({log_path!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"kind": kind, "prompt": prompt}}) + "\\n")
if kind == "triage":
    out = {{
        "response": json.dumps({triage_data!r}),
        "stats": {{"models": {{"gemini-2.5-pro": {{"tokens": {{"prompt": 120, "candidates": 30, "cached": 0, "total": 150}}}}}}}},
    }}
    sys.stdout.write(json.dumps(out))
elif kind == "angle_b":
    idx = int(open({b_idx_path!r}, encoding="utf-8").read().strip() or "0") if os.path.exists({b_idx_path!r}) else 0
    arr = {rev_b_list!r}
    resp = arr[min(idx, len(arr) - 1)]
    open({b_idx_path!r}, "w", encoding="utf-8").write(str(idx + 1))
    out = {{
        "response": json.dumps(resp),
        "stats": {{"models": {{"gemini-2.5-pro": {{"tokens": {{"prompt": {angle_b_usage_tokens - 40}, "candidates": 40, "cached": 0, "total": {angle_b_usage_tokens} }}}}}}}},
    }}
    sys.stdout.write(json.dumps(out))
else:
    idx = int(open({a_idx_path!r}, encoding="utf-8").read().strip() or "0") if os.path.exists({a_idx_path!r}) else 0
    arr = {rev_a_list!r}
    resp = arr[min(idx, len(arr) - 1)]
    open({a_idx_path!r}, "w", encoding="utf-8").write(str(idx + 1))
    out = {{
        "response": json.dumps(resp),
        "stats": {{"models": {{"gemini-2.5-pro": {{"tokens": {{"prompt": 160, "candidates": 40, "cached": 0, "total": 200}}}}}}}},
    }}
    sys.stdout.write(json.dumps(out))
""",
        )
        return script, log_path

    def _make_coder(self, name: str, fix_body_py: str) -> tuple[str, str]:
        log_path = os.path.join(self.agents.path, f"{name}-calls.jsonl")
        script = _write_exec(
            os.path.join(self.agents.path, name),
            f"""
import json, os, sys
prompt = sys.stdin.read()
with open({log_path!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"model_env": os.environ.get("NO_SLOP_PR_CODER_MODEL"), "prompt": prompt}}) + "\\n")
{fix_body_py}
""",
        )
        return script, log_path

    def test_auto_fast_lane_on_l1_and_dual_lane_on_l2_triggers_and_overrides(self) -> None:
        coder_l1, _ = self._make_coder(
            "cod-l1",
            """
with open("src/svc.py", "w", encoding="utf-8") as fh:
    fh.write("def parse(v):\\n    return (v or '').strip()\\n")
sys.stdout.write(json.dumps({"summary": "Guard None in parse().", "files_changed": ["src/svc.py"]}))
""",
        )
        # 1. --review-lane auto on clean L1 diff -> 1 review call, 0 Angle B calls
        rev_l1, rev_l1_log = self._make_reviewer("rev-auto-l1", triage_tier="L1")
        sdir_l1 = os.path.join(self.repo.external_dir, "s-auto-l1")
        code, out, err = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--review-lane", "auto",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder_l1), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_l1), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_l1, "--json",
        )
        self.assertEqual(code, 0, out + err)
        st_l1 = json.loads(out)["state"]
        self.assertEqual(st_l1["review_lane_used"], "fast")
        self.assertIsNone(st_l1["review_angle_b_receipt_path"])
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_l1_log)], ["triage", "review"])
        with open(st_l1["pr_draft_path"], encoding="utf-8") as dfh:
            draft_l1 = dfh.read()
        self.assertIn("**Review lane:** `fast`", draft_l1)
        self.assertNotIn("Angle B receipt", draft_l1)

        # 2. --review-lane auto on sensitive path (src/auth/token.py) -> auto-upgrades to Dual Lane (2 review calls!)
        coder_auth, _ = self._make_coder(
            "cod-auth",
            """
with open("src/auth/token.py", "w", encoding="utf-8") as fh:
    fh.write("def normalize_token(tok):\\n    return (tok or '').strip()\\n")
sys.stdout.write(json.dumps({"summary": "Guard None in normalize_token().", "files_changed": ["src/auth/token.py"]}))
""",
        )
        rev_auth, rev_auth_log = self._make_reviewer("rev-auth", triage_tier="L1")
        sdir_auth = os.path.join(self.repo.external_dir, "s-auto-auth")
        code_a, out_a, err_a = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--review-lane", "auto",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder_auth), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_auth), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_auth, "--json",
        )
        self.assertEqual(code_a, 0, out_a + err_a)
        st_a = json.loads(out_a)["state"]
        self.assertEqual(st_a["review_lane_used"], "dual")
        self.assertTrue(os.path.isfile(st_a["review_angle_b_receipt_path"]))
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_auth_log)], ["triage", "review", "angle_b"])
        self.assertEqual([(u["stage"], u["round_num"]) for u in st_a["usage_ledger"]], [
            ("triage", 0), ("fix", 1), ("review", 1), ("review_angle_b", 1)
        ])
        with open(st_a["pr_draft_path"], encoding="utf-8") as dfh:
            draft_a = dfh.read()
        above_a, below_a = draft_a.split("<!-- LOCAL-ONLY WORKSPACE FOOTER", 1)
        self.assertIn("**Review lane:** `dual (L2)`", above_a)
        self.assertIn("`APPROVE` (score `94/100`", above_a)
        self.assertNotIn(st_a["review_angle_b_receipt_path"], above_a)
        self.assertIn(st_a["review_angle_b_receipt_path"], below_a)

        # 3. --review-lane auto on >= 3 prod files -> auto-upgrades to Dual Lane
        coder_3f, _ = self._make_coder(
            "cod-3f",
            """
for fname, var in (("src/mod_a.py", "A"), ("src/mod_b.py", "B"), ("src/mod_c.py", "C")):
    with open(fname, "w", encoding="utf-8") as fh:
        fh.write(f"{var} = 10\\n")
sys.stdout.write(json.dumps({"summary": "Update 3 modules.", "files_changed": ["src/mod_a.py", "src/mod_b.py", "src/mod_c.py"]}))
""",
        )
        rev_3f, rev_3f_log = self._make_reviewer("rev-3f", triage_tier="L1")
        code_3f, out_3f, err_3f = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--review-lane", "auto",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder_3f), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_3f), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", os.path.join(self.repo.external_dir, "s-auto-3f"), "--json",
        )
        self.assertEqual(code_3f, 0, out_3f + err_3f)
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_3f_log)], ["triage", "review", "angle_b"])

        # 4. --review-lane auto on >35 prod_net under internal-dev -> auto-upgrades to Dual Lane
        coder_big, _ = self._make_coder(
            "cod-big",
            """
body = "def parse(v):\\n    return (v or '').strip()\\n" + "\\n".join(f"X_{i} = {i}" for i in range(42)) + "\\n"
with open("src/svc.py", "w", encoding="utf-8") as fh:
    fh.write(body)
sys.stdout.write(json.dumps({"summary": "Larger internal change.", "files_changed": ["src/svc.py"]}))
""",
        )
        rev_big, rev_big_log = self._make_reviewer("rev-big", triage_tier="L1")
        code_big, out_big, err_big = self._run_cli(
            "--brief", self.brief_path, "--profile", "internal-dev", "--skip-triage", "--skip-repro",
            "--review-lane", "auto",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder_big), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_big), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", os.path.join(self.repo.external_dir, "s-auto-big"), "--json",
        )
        self.assertEqual(code_big, 0, out_big + err_big)
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_big_log)], ["review", "angle_b"])

        # 5. --review-lane fast forces single review even on sensitive L2 path
        rev_fast, rev_fast_log = self._make_reviewer("rev-fast", triage_tier="L2")
        code_f, out_f, err_f = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--review-lane", "fast",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder_auth), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_fast), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", os.path.join(self.repo.external_dir, "s-forced-fast"), "--json",
        )
        self.assertEqual(code_f, 0, out_f + err_f)
        self.assertEqual(json.loads(out_f)["state"]["review_lane_used"], "fast")
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_fast_log)], ["triage", "review"])

        # 6. --review-lane dual forces Angle A + Angle B on L1 with min_score=85 (and supports dedicated --angle-b-*)
        rev_a_only, rev_a_only_log = self._make_reviewer("rev-a-only", triage_tier="L1")
        rev_b_only, rev_b_only_log = self._make_reviewer(
            "rev-b-only",
            angle_b_responses=[_angle_b_json("APPROVE", 86, reviewer_model="gpt-5-codex")],
        )
        code_d, out_d, err_d = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--review-lane", "dual",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder_l1), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_a_only), "--reviewer-model", "gemini-2.5-pro",
            "--angle-b-agent", "custom", "--angle-b-cmd", shlex.quote(rev_b_only), "--angle-b-model", "gpt-5-codex",
            "--state-dir", os.path.join(self.repo.external_dir, "s-forced-dual-l1"), "--json",
        )
        self.assertEqual(code_d, 0, out_d + err_d)
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_a_only_log)], ["triage", "review"])
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_b_only_log)], ["angle_b"])
        with open(json.loads(out_d)["state"]["pr_draft_path"], encoding="utf-8") as dfh:
            self.assertIn("`dual (L1)` — **Angle B (strict maintainer):** `APPROVE` (score `86/100`, reviewer=`gpt-5-codex`)", dfh.read())

    def test_val41_10_partial_failure_round2_recovery_and_contradiction_rejection(self) -> None:
        # Angle A=SHIP, Angle B=FIX_FIRST (round 1) -> Round 2 Fix receives Angle B issues in <=1.5KB handoff -> recovers!
        coder_2r, cod_log = self._make_coder(
            "cod-2r-ab",
            """
with open("src/svc.py", "w", encoding="utf-8") as fh:
    if "ANGLE_B_BLOCKING" in prompt:
        fh.write("def parse(v):\\n    return '' if v is None else v.strip()\\n")
        summary = "Removed extra helper per Angle B feedback."
    else:
        fh.write("def _helper(v):\\n    return '' if v is None else v.strip()\\n\\ndef parse(v):\\n    return _helper(v)\\n")
        summary = "Added helper for None guard."
sys.stdout.write(json.dumps({"summary": summary, "files_changed": ["src/svc.py"]}))
""",
        )
        rev_rec, rev_log = self._make_reviewer(
            "rev-ab-recover",
            triage_tier="L2",
            review_a_responses=[_review_a_json("SHIP"), _review_a_json("SHIP")],
            angle_b_responses=[
                _angle_b_json(
                    "FIX_FIRST",
                    78,
                    blocking_issues=["Inline unnecessary _helper wrapper in src/svc.py"],
                    subtraction_suggestions=["Delete _helper and return directly in parse()"],
                    summary="Over-engineered helper for a 1-line None guard.",
                ),
                _angle_b_json("APPROVE", 95, summary="Clean 1-line origin fix approved."),
            ],
        )
        sdir = os.path.join(self.repo.external_dir, "s-ab-recover")
        code, out, err = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--max-rounds", "2", "--review-lane", "auto",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder_2r), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_rec), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code, 0, out + err)
        st = json.loads(out)["state"]
        self.assertEqual(st["phase"], "completed")
        self.assertEqual(len(st["attempts"]), 2)
        self.assertEqual(st["attempts"][0]["review_verdict"], "SHIP")
        self.assertEqual(st["attempts"][0]["review_angle_b_verdict"], "FIX_FIRST")
        self.assertEqual(st["attempts"][0]["review_angle_b_score"], 78)
        self.assertEqual(st["attempts"][1]["review_angle_b_verdict"], "APPROVE")
        self.assertEqual(st["attempts"][1]["review_angle_b_score"], 95)

        # Verify Round 1 -> Round 2 handoff is <= 1.5KB and carries Angle B's blocking issue
        handoff_path = os.path.join(sdir, "handoffs", "review-round-1-to-fix.json")
        with open(handoff_path, encoding="utf-8") as hfh:
            raw_h = hfh.read().strip()
        self.assertLessEqual(len(raw_h.encode("utf-8")), DEFAULT_HANDOFF_MAX_BYTES)
        parsed_h = json.loads(raw_h)
        self.assertTrue(any("Inline unnecessary _helper" in r for r in parsed_h["blocking_reasons"]))
        # C5 regression: subtraction_suggestions must never be appended to blocking_reasons
        self.assertFalse(any("ANGLE_B_SUBTRACT" in r for r in parsed_h["blocking_reasons"]))
        self.assertEqual(len(self._read_jsonl(cod_log)), 2)
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_log)], ["triage", "review", "angle_b", "review", "angle_b"])

        # Contradiction guard live: Angle A=SHIP, Angle B claims APPROVE with score 82 (<90 on L2) -> rejected!
        rev_contra, _ = self._make_reviewer(
            "rev-contra",
            triage_tier="L2",
            angle_b_responses=[_angle_b_json("APPROVE", 82, summary="Approving despite low score.")],
        )
        code_c, out_c, err_c = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--max-rounds", "1", "--review-lane", "auto",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder_2r), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_contra), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", os.path.join(self.repo.external_dir, "s-ab-contra"), "--json",
        )
        self.assertEqual(code_c, 1, err_c)
        st_c = json.loads(out_c)["state"]
        self.assertEqual(st_c["phase"], "escalated")
        self.assertTrue(
            any("ANGLE_B_SCORE_BELOW_THRESHOLD" in r for r in st_c["attempts"][0]["blocking_reasons"]),
            st_c["attempts"][0]["blocking_reasons"],
        )

    def test_val41_10_angle_b_drop_and_angle_a_drop_abort_immediately_with_zero_round2(self) -> None:
        coder, cod_log = self._make_coder(
            "cod-drop",
            """
with open("src/svc.py", "w", encoding="utf-8") as fh:
    fh.write("def parse(v):\\n    return (v or '').strip()\\n")
sys.stdout.write(json.dumps({"summary": "Guard None.", "files_changed": ["src/svc.py"]}))
""",
        )
        # 1. Angle A=SHIP, Angle B=DROP with max-rounds=3 -> aborts immediately (0 Round 2 calls!)
        rev_ab_drop, rev_ab_drop_log = self._make_reviewer(
            "rev-ab-drop",
            triage_tier="L2",
            review_a_responses=[_review_a_json("SHIP")],
            angle_b_responses=[_angle_b_json("DROP", 15, vetoes=["Veto 1: unreachable premise"], summary="Caller already validates non-None.")],
        )
        sdir_b = os.path.join(self.repo.external_dir, "s-ab-drop")
        code_b, out_b, err_b = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--max-rounds", "3", "--review-lane", "auto",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_ab_drop), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_b, "--json",
        )
        self.assertEqual(code_b, 1, err_b)
        st_b = json.loads(out_b)["state"]
        self.assertEqual(st_b["phase"], "dropped")
        self.assertTrue(st_b["stop_reason"].startswith("ANGLE_B_DROP:"))
        self.assertEqual(len(st_b["attempts"]), 1)
        self.assertEqual(len(self._read_jsonl(cod_log)), 1)
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_ab_drop_log)], ["triage", "review", "angle_b"])

        # 2. Angle A=DROP on dual lane -> aborts immediately without invoking Angle B or Round 2!
        coder2, cod2_log = self._make_coder(
            "cod-drop2",
            """
with open("src/svc.py", "w", encoding="utf-8") as fh:
    fh.write("def parse(v):\\n    return (v or '').strip()\\n")
sys.stdout.write(json.dumps({"summary": "Guard None.", "files_changed": ["src/svc.py"]}))
""",
        )
        rev_a_drop, rev_a_drop_log = self._make_reviewer(
            "rev-a-drop",
            triage_tier="L2",
            review_a_responses=[_review_a_json("DROP", summary="Synthetic edge case.")],
        )
        code_a, out_a, err_a = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--max-rounds", "3", "--review-lane", "dual",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder2), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_a_drop), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", os.path.join(self.repo.external_dir, "s-a-drop"), "--json",
        )
        self.assertEqual(code_a, 1, err_a)
        st_a = json.loads(out_a)["state"]
        self.assertEqual(st_a["phase"], "dropped")
        self.assertTrue(st_a["stop_reason"].startswith("REVIEW_DROP:"))
        self.assertEqual(len(self._read_jsonl(cod2_log)), 1)
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_a_drop_log)], ["triage", "review"])

    def test_val41_06_tiered_round2_coder_escalation_and_preflight_validation(self) -> None:
        primary_coder, primary_log = self._make_coder(
            "cod-primary",
            """
with open("src/svc.py", "w", encoding="utf-8") as fh:
    fh.write("def _tmp(v):\\n    return (v or '').strip()\\n\\ndef parse(v):\\n    return _tmp(v)\\n")
sys.stdout.write(json.dumps({
    "type": "result",
    "result": json.dumps({"summary": "Round 1 draft fix.", "files_changed": ["src/svc.py"]}),
    "usage": {"input_tokens": 110, "output_tokens": 40, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
    "total_cost_usd": 0.002,
}))
""",
        )
        retry_coder, retry_log = self._make_coder(
            "cod-retry",
            """
with open("src/svc.py", "w", encoding="utf-8") as fh:
    fh.write("def parse(v):\\n    return '' if v is None else v.strip()\\n")
sys.stdout.write(json.dumps({
    "type": "result",
    "result": json.dumps({"summary": "Round 2 escalated clean fix.", "files_changed": ["src/svc.py"]}),
    "usage": {"input_tokens": 200, "output_tokens": 60, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
    "total_cost_usd": 0.009,
}))
""",
        )
        rev, _ = self._make_reviewer(
            "rev-esc",
            triage_tier="L2",
            review_a_responses=[_review_a_json("FIX_FIRST"), _review_a_json("SHIP")],
            angle_b_responses=[_angle_b_json("APPROVE", 96)],
        )

        # 1. Pre-flight failures (exit 2, 0 worktree/agent calls)
        for bad_args in (
            ("--coder-retry-model", "gemini-2.5-flash"),  # same family as --reviewer-model gemini-2.5-pro
            ("--coder-retry-model", "unspecified"),  # placeholder rejected
            ("--coder-retry-model", ""),  # empty rejected
            ("--angle-b-model", "claude-sonnet-4"),  # same family as --coder-model claude-sonnet-4
            ("--angle-b-model", "gpt-5-codex", "--coder-retry-model", "gpt-5-mini"),  # retry same family as angle-b
        ):
            with self.subTest(bad_args=bad_args):
                code_b, _, _ = self._run_cli(
                    "--brief", self.brief_path, "--skip-repro",
                    "--coder-agent", "custom", "--coder-cmd", shlex.quote(primary_coder), "--coder-model", "claude-sonnet-4",
                    "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev), "--reviewer-model", "gemini-2.5-pro",
                    *bad_args,
                    "--state-dir", os.path.join(self.repo.external_dir, "s-preflight-bad"),
                )
                self.assertEqual(code_b, 2)

        # 2. Dry-run displays review_lane, angle_b_*, coder_retry_* in JSON and human format
        code_dry, out_dry, err_dry = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--review-lane", "dual",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(primary_coder), "--coder-model", "claude-sonnet-4",
            "--coder-retry-agent", "custom", "--coder-retry-cmd", shlex.quote(retry_coder), "--coder-retry-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", os.path.join(self.repo.external_dir, "s-dry-s3"), "--dry-run", "--json",
        )
        self.assertEqual(code_dry, 0, err_dry)
        plan = json.loads(out_dry)
        self.assertEqual(plan["review_lane"], "dual")
        self.assertEqual(plan["coder_retry_agent"], "custom")
        self.assertEqual(plan["coder_retry_model"], "claude-opus-5")
        self.assertEqual(plan["angle_b_model"], "gemini-2.5-pro")

        code_dry_h, out_dry_h, err_dry_h = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--review-lane", "dual",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(primary_coder), "--coder-model", "claude-sonnet-4",
            "--coder-retry-agent", "custom", "--coder-retry-cmd", shlex.quote(retry_coder), "--coder-retry-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", os.path.join(self.repo.external_dir, "s-dry-s3-h"), "--dry-run",
        )
        self.assertEqual(code_dry_h, 0, err_dry_h)
        self.assertIn("coder_retry=custom:claude-opus-5", out_dry_h)
        self.assertIn("review_lane=dual", out_dry_h)
        self.assertIn("angle_b=custom:gemini-2.5-pro", out_dry_h)

        # 3. Real Round 1 -> Round 2 escalation uses retry coder and records retry model in StageUsage + receipts!
        sdir = os.path.join(self.repo.external_dir, "s-esc-run")
        code, out, err = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--max-rounds", "2", "--review-lane", "auto",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(primary_coder), "--coder-model", "claude-sonnet-4",
            "--coder-retry-agent", "custom", "--coder-retry-cmd", shlex.quote(retry_coder), "--coder-retry-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code, 0, out + err)
        st = json.loads(out)["state"]
        self.assertEqual(st["phase"], "completed")
        self.assertEqual(len(self._read_jsonl(primary_log)), 1)
        self.assertEqual(len(self._read_jsonl(retry_log)), 1)
        self.assertEqual(self._read_jsonl(primary_log)[0]["model_env"], "claude-sonnet-4")
        self.assertEqual(self._read_jsonl(retry_log)[0]["model_env"], "claude-opus-5")

        fix_entries = [u for u in st["usage_ledger"] if u["stage"] == "fix"]
        self.assertEqual([(u["round_num"], u["model"]) for u in fix_entries], [(1, "claude-sonnet-4"), (2, "claude-opus-5")])

        with open(st["review_receipt_path"], encoding="utf-8") as afh:
            self.assertEqual(json.load(afh)["author_model"], "claude-opus-5")
        with open(st["review_angle_b_receipt_path"], encoding="utf-8") as bfh:
            self.assertEqual(json.load(bfh)["author_model"], "claude-opus-5")
        with open(st["pr_draft_path"], encoding="utf-8") as dfh:
            self.assertIn("author=`claude-opus-5`", dfh.read())

        # 4. run.coder_retry_model from config file is enforced in pre-flight too
        cfg_file = self.repo.write_external(
            "retry-cfg.yml",
            "profile: oss-pr\nrun:\n  review_lane: dual\n  coder_retry_model: gemini-2.5-flash\n",
        )
        code_cfg_bad, _, err_cfg_bad = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--config", cfg_file,
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(primary_coder), "--coder-model", "claude-sonnet-4",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", os.path.join(self.repo.external_dir, "s-cfg-bad"),
        )
        self.assertEqual(code_cfg_bad, 2, err_cfg_bad)

    def test_verified_resume_re_verifies_angle_b_and_budget_guard_before_after_angle_b(self) -> None:
        coder, _ = self._make_coder(
            "cod-ver-ab",
            """
with open("src/svc.py", "w", encoding="utf-8") as fh:
    fh.write("def parse(v):\\n    return (v or '').strip()\\n")
sys.stdout.write(json.dumps({
    "type": "result",
    "result": json.dumps({"summary": "Guard None.", "files_changed": ["src/svc.py"]}),
    "usage": {"input_tokens": 100, "output_tokens": 50, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
    "total_cost_usd": 0.002,
}))
""",
        )
        # 1. Budget stops right BEFORE Angle B (triage=150 + fix=150 + review=200 = 500 >= max_tokens=500 -> 0 Angle B calls!)
        rev_pre, rev_pre_log = self._make_reviewer("rev-pre-ab", triage_tier="L2")
        sdir_pre = os.path.join(self.repo.external_dir, "s-budget-pre-ab")
        code_p, out_p, err_p = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--max-tokens", "500", "--review-lane", "auto",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_pre), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_pre, "--json",
        )
        self.assertEqual(code_p, 1, err_p)
        st_p = json.loads(out_p)["state"]
        self.assertEqual(st_p["phase"], "escalated")
        self.assertTrue(st_p["stop_reason"].startswith("BUDGET_EXCEEDED"))
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_pre_log)], ["triage", "review"])

        # 2. Budget stops right AFTER Angle B passes (triage=150 + fix=150 + review=200 = 500 < 600, angle_b=200 -> 700 > 600 -> verified!)
        rev_post, rev_post_log = self._make_reviewer("rev-post-ab", triage_tier="L2", angle_b_usage_tokens=200)
        sdir_post = os.path.join(self.repo.external_dir, "s-budget-post-ab")
        code_v, out_v, err_v = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--max-tokens", "600", "--review-lane", "auto",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_post), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_post, "--json",
        )
        self.assertEqual(code_v, 1, err_v)
        st_v = json.loads(out_v)["state"]
        self.assertEqual(st_v["phase"], "escalated")
        self.assertEqual(st_v["last_completed_phase"], "verified")
        self.assertEqual(st_v["review_lane_used"], "dual")
        ab_receipt_path = st_v["review_angle_b_receipt_path"]
        self.assertTrue(os.path.isfile(ab_receipt_path))

        # Corrupting Angle B receipt -> --resume fails cleanly with exit 2!
        with open(ab_receipt_path, encoding="utf-8") as fh:
            good_receipt = fh.read()
        with open(ab_receipt_path, "w", encoding="utf-8") as fh:
            fh.write("{corrupt-json")
        out_cor, err_cor = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_cor), contextlib.redirect_stderr(err_cor):
            code_cor = main(["run", "--resume", sdir_post, "--max-tokens", "5000", "--json"])
        self.assertEqual(code_cor, 2)
        self.assertIn("Angle B receipt verification failed", err_cor.getvalue())

        # Deleting Angle B receipt -> --resume fails cleanly with exit 2!
        os.unlink(ab_receipt_path)
        out_del, err_del = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_del), contextlib.redirect_stderr(err_del):
            code_del = main(["run", "--resume", sdir_post, "--max-tokens", "5000", "--json"])
        self.assertEqual(code_del, 2)
        self.assertIn("Angle B receipt not found", err_del.getvalue())

        # Restoring valid Angle B receipt -> --resume completes with 0 additional LLM calls!
        with open(ab_receipt_path, "w", encoding="utf-8") as fh:
            fh.write(good_receipt)
        calls_before = len(self._read_jsonl(rev_post_log))
        out_ok, err_ok = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_ok), contextlib.redirect_stderr(err_ok):
            code_ok = main(["run", "--resume", sdir_post, "--max-tokens", "5000", "--json"])
        self.assertEqual(code_ok, 0, out_ok.getvalue() + err_ok.getvalue())
        self.assertEqual(json.loads(out_ok.getvalue())["state"]["phase"], "completed")
        self.assertEqual(len(self._read_jsonl(rev_post_log)), calls_before)

    def test_val41_07_and_08_angle_b_timeout_sigint_pgid_cleanup_and_resume_option_persistence(self) -> None:
        if os.name != "posix":
            return

        coder, _ = self._make_coder(
            "cod-sig",
            """
with open("src/svc.py", "w", encoding="utf-8") as fh:
    fh.write("def parse(v):\\n    return (v or '').strip()\\n")
sys.stdout.write(json.dumps({"summary": "Guard None.", "files_changed": ["src/svc.py"]}))
""",
        )
        rev_a, _ = self._make_reviewer("rev-a-sig", triage_tier="L1")

        # 1. Angle B timeout kills entire process group (including SIGTERM-ignoring grandchild) and leaves 0 prompt tempfiles
        to_pid_file = os.path.join(self.repo.external_dir, "ab-timeout.pid")
        ab_timeout_script = _write_exec(
            os.path.join(self.agents.path, "ab-timeout"),
            f"""
import subprocess, sys, threading
child = subprocess.Popen([sys.executable, "-c", "import signal, threading; signal.signal(signal.SIGTERM, signal.SIG_IGN); threading.Event().wait(60)"])
open({to_pid_file!r}, "w", encoding="utf-8").write(str(child.pid))
threading.Event().wait(60)
""",
        )
        tmp_before = set(os.listdir(tempfile.gettempdir()))
        sdir_to = os.path.join(self.repo.external_dir, "s-ab-timeout")
        code_to, out_to, err_to = self._run_cli(
            "--brief", self.brief_path, "--skip-triage", "--skip-repro", "--max-rounds", "1",
            "--timeout", "1", "--review-lane", "dual",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-sonnet-4",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_a), "--reviewer-model", "gemini-2.5-pro",
            "--angle-b-agent", "custom", "--angle-b-cmd", f"{shlex.quote(ab_timeout_script)} {{prompt_file}}", "--angle-b-model", "gpt-5-codex",
            "--state-dir", sdir_to, "--json",
        )
        self.assertEqual(code_to, 1, err_to)
        st_to = json.loads(out_to)["state"]
        self.assertTrue(
            any("ANGLE_B_ERROR" in r and "timed out" in r for r in st_to["attempts"][0]["blocking_reasons"]),
            st_to["attempts"][0]["blocking_reasons"],
        )
        with open(to_pid_file, encoding="utf-8") as pfh:
            to_child_pid = int(pfh.read().strip())
        self.assertIn(_process_termination_state(to_child_pid), ("reaped", "zombie"))
        leaked = [
            f for f in (set(os.listdir(tempfile.gettempdir())) - tmp_before)
            if f.startswith("no-slop-pr-prompt-")
        ]
        self.assertEqual(leaked, [])

        # 2. Real SIGINT during Angle B kills child group, exits 130 with 0 traceback, persists run_options, and resumes cleanly!
        sig_pid_file = os.path.join(self.repo.external_dir, "ab-sigint.pid")
        ab_resumed_marker = os.path.join(self.repo.external_dir, "ab-resumed.txt")
        ab_sigint_script = _write_exec(
            os.path.join(self.agents.path, "ab-sigint"),
            f"""
import json, os, subprocess, sys, threading
if not os.path.isfile({sig_pid_file!r}):
    child = subprocess.Popen([sys.executable, "-c", "import signal, threading; signal.signal(signal.SIGTERM, signal.SIG_IGN); threading.Event().wait(60)"])
    open({sig_pid_file!r}, "w", encoding="utf-8").write(str(child.pid))
    threading.Event().wait(60)
open({ab_resumed_marker!r}, "w", encoding="utf-8").write("resumed-angle-b")
sys.stdout.write(json.dumps({_angle_b_json("APPROVE", 91, reviewer_model="gpt-5-codex")!r}))
""",
        )
        retry_stub, _ = self._make_coder("cod-retry-persist", "sys.stdout.write('{}')\n")
        sdir_sig = os.path.join(self.repo.external_dir, "s-ab-sigint")
        env = dict(os.environ)
        env["PYTHONPATH"] = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
        proc = subprocess.Popen(
            [
                sys.executable, "-m", "no_slop_pr", "run",
                "--repo", self.repo.root, "--base", "main",
                "--brief", self.brief_path, "--skip-triage", "--skip-repro",
                "--review-lane", "dual",
                "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-sonnet-4",
                "--coder-retry-agent", "custom", "--coder-retry-cmd", shlex.quote(retry_stub), "--coder-retry-model", "claude-opus-5",
                "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_a), "--reviewer-model", "gemini-2.5-pro",
                "--angle-b-agent", "custom", "--angle-b-cmd", shlex.quote(ab_sigint_script), "--angle-b-model", "gpt-5-codex",
                "--state-dir", sdir_sig,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        waited = 0.0
        while not os.path.isfile(sig_pid_file) and waited < 15.0:
            threading.Event().wait(0.05)
            waited += 0.05
        self.assertTrue(os.path.isfile(sig_pid_file), "Angle B subprocess never signaled readiness")
        with open(sig_pid_file, encoding="utf-8") as pfh:
            sig_child_pid = int(pfh.read().strip())
        proc.send_signal(signal.SIGINT)
        _, stderr_text = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 130, stderr_text)
        self.assertNotIn("Traceback", stderr_text)
        self.assertIn(_process_termination_state(sig_child_pid), ("reaped", "zombie"))

        _, loaded = load_state(sdir_sig)
        self.assertEqual(loaded.phase, "fixing")
        self.assertEqual(loaded.stop_reason, "INTERRUPTED")
        self.assertEqual(loaded.run_options["review_lane"], "dual")
        self.assertEqual(loaded.run_options["angle_b_agent"], "custom")
        self.assertEqual(loaded.run_options["angle_b_cmd"], shlex.quote(ab_sigint_script))
        self.assertEqual(loaded.run_options["angle_b_model"], "gpt-5-codex")
        self.assertEqual(loaded.run_options["coder_retry_agent"], "custom")
        self.assertEqual(loaded.run_options["coder_retry_cmd"], shlex.quote(retry_stub))
        self.assertEqual(loaded.run_options["coder_retry_model"], "claude-opus-5")

        # Bare --resume restores all persisted Slice 3 run_options and completes cleanly!
        out_r, err_r = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_r), contextlib.redirect_stderr(err_r):
            code_r = main(["run", "--resume", sdir_sig, "--json"])
        self.assertEqual(code_r, 0, out_r.getvalue() + err_r.getvalue())
        st_r = json.loads(out_r.getvalue())["state"]
        self.assertEqual(st_r["phase"], "completed")
        self.assertEqual(st_r["review_lane_used"], "dual")
        self.assertTrue(os.path.isfile(ab_resumed_marker))


if __name__ == "__main__":
    unittest.main()
