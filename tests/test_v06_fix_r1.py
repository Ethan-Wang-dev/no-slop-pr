"""TDD regression tests for v0.6 Round-1 audit fixes (P1-1..3, P2-1..8, P3, l1-bug-01/02)."""

from __future__ import annotations

from dataclasses import replace
import datetime
import json
import os
import tempfile
import unittest
from unittest import mock

from tests.helpers import TempGitRepo

from no_slop_pr.checks.engine import redact_sensitive_text
from no_slop_pr.commands.review import parse_agent_output_with_semantic
from no_slop_pr.commands import run as run_cmd
from no_slop_pr.config import (
    BudgetConfig,
    _apply_feature_budget,
    apply_tier_budget,
    build_config,
    parse_minimal_yaml,
    profile_defaults,
)
from no_slop_pr.models import (
    AttemptRecord,
    CheckResult,
    DiffMetrics,
    PipelineError,
    RunState,
    TaskBrief,
)
from no_slop_pr.pipeline import guards, runner
from no_slop_pr.pipeline.guards import (
    build_controversy_banner,
    verify_angle_b_receipt,
)
from no_slop_pr.pipeline.runner import (
    AngleBStageResult,
    ReviewStageResult,
    RunOptions,
    _controversy_entries,
    _escalate_run,
    _is_soft_blocker,
    _next_action_options,
    _sanitize_commit_subject,
    _write_stuck_diagnostic,
    build_stuck_diagnostic,
    render_pr_draft,
)
from no_slop_pr.pipeline.state import load_state
from no_slop_pr.prompts import HARNESS_VERIFICATION_NOTE, PR_DRAFT_TEMPLATE, PR_FACTS_TEMPLATE
from no_slop_pr.verify import _check_session_ids, verify_receipt

SYNTH_HOME = "/Users" + "/alice"
SYNTH_LINUX_HOME = "/home" + "/alice"
SYNTH_WIN_HOME = "C:\\Users" + "\\alice"
SYNTH_SK_SHORT = "sk-" + "secret123456"
SYNTH_GHP_SHORT = "ghp_" + "abcd1234"
SYNTH_PEM_HEAD = "-----BEGIN RSA " + "PRIVATE KEY-----"
SYNTH_PEM_END = "-----END RSA " + "PRIVATE KEY-----"
FIXED_NOW = datetime.datetime(2027, 1, 1, 10, 0, 0, tzinfo=datetime.timezone.utc)


def _make_options(repo_root: str, state_dir: str, worktree_dir: str, **overrides) -> RunOptions:
    base = dict(
        repo_root=repo_root,
        base_ref="main",
        profile="oss-pr",
        mode="contributor",
        config_path=None,
        no_config=False,
        coder_agent="custom",
        coder_cmd="true",
        coder_model="claude-opus-5",
        reviewer_agent="custom",
        reviewer_cmd="true",
        reviewer_model="gemini-2.5-pro",
        triage_agent="custom",
        triage_cmd="true",
        triage_model="gemini-2.5-pro",
        repro_cmd="pytest tests/test_a.py",
        test_cmd="pytest tests/test_a.py",
        max_rounds=2,
        timeout=30,
        cmd_timeout=30,
        state_dir=state_dir,
        worktree_dir=worktree_dir,
        branch_name="no-slop-pr/fix-a",
    )
    base.update(overrides)
    return RunOptions(**base)


def _make_state(repo_root: str, base_sha: str, worktree_path: str | None = None, **overrides) -> RunState:
    base = dict(
        run_id="20270101-fix-r1-abc123",
        repo_root=repo_root,
        base_ref="main",
        base_sha=base_sha,
        brief=TaskBrief(source="brief", trust="trusted", title="Fix issue", body="Details."),
        worktree_path=worktree_path,
        branch_name="no-slop-pr/fix-a",
        repro_command="pytest tests/test_a.py",
        repro_files={"tests/test_a.py": "d" * 64},
        repro_red_exit_code=1,
        repro_red_output_tail="AssertionError",
    )
    base.update(overrides)
    return RunState(**base)


def _make_receipt(head_sha: str, **overrides) -> dict:
    rec = {
        "head_sha": head_sha,
        "verdict": "SHIP",
        "author_model": "claude-opus-5",
        "reviewer_model": "gemini-2.5-pro",
        "checked_at": FIXED_NOW.isoformat().replace("+00:00", "Z"),
        "niche_preconditions": [],
        "evidence_refs": ["pytest tests/test_a.py"],
        "caller_reachability": "verified",
    }
    rec.update(overrides)
    return rec


def _make_angle_b_receipt(head_sha: str, **overrides) -> dict:
    rec = {
        "head_sha": head_sha,
        "base_ref": "a" * 40,
        "verdict": "APPROVE",
        "scores": {
            "signal": 18,
            "scope_correctness": 18,
            "verification": 22,
            "risk_honesty": 14,
            "readability": 18,
        },
        "effective_max": 100,
        "vetoes": [],
        "blocking_issues": [],
        "subtraction_suggestions": [],
        "summary": "Clean minimal fix.",
        "author_model": "claude-opus-5",
        "reviewer_model": "gemini-2.5-pro",
        "effective_tier": "L1",
        "checked_at": FIXED_NOW.isoformat().replace("+00:00", "Z"),
    }
    rec.update(overrides)
    return rec


class TestP1Blockers(unittest.TestCase):
    """P1-1 (banner/diagnostic redaction), P1-2 (session_ids >= 2), P1-3 (semantic_items blocks rewrite)."""

    def test_p1_1_redact_sensitive_text_patterns(self) -> None:
        self.assertEqual(
            redact_sensitive_text(f"see {SYNTH_HOME}/notes/x.md and {SYNTH_LINUX_HOME}/y.py and {SYNTH_WIN_HOME}\\z.py"),
            "see [REDACTED_PATH]/notes/x.md and [REDACTED_PATH]/y.py and [REDACTED_PATH]/z.py",
        )
        self.assertEqual(redact_sensitive_text(f"bare {SYNTH_HOME}"), "bare [REDACTED_PATH]")
        self.assertEqual(redact_sensitive_text(f"tok={SYNTH_SK_SHORT}"), "tok=[REDACTED_SECRET]")
        self.assertEqual(redact_sensitive_text(f"gh={SYNTH_GHP_SHORT}"), "gh=[REDACTED_SECRET]")
        for tail in (f"\n{SYNTH_PEM_END}", ""):
            pem = f"{SYNTH_PEM_HEAD}\nMIIEbody{tail}"
            self.assertEqual(redact_sensitive_text(f"x {pem}"), "x [REDACTED_SECRET]")
        # Guard: ordinary prose stays intact
        prose = "risk-based sk-estimator at https://example.com/home/page"
        self.assertEqual(redact_sensitive_text(prose), prose)

    def test_n4_redact_sensitive_text_bearer_front_pem_wsl_cjk(self) -> None:
        # Authorization: Bearer tokens (mixed/lower case)
        self.assertEqual(
            redact_sensitive_text("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig"),
            "Authorization: Bearer [REDACTED_SECRET]",
        )
        self.assertEqual(
            redact_sensitive_text("authorization: bearer tok_abc123XYZ"),
            "authorization: bearer [REDACTED_SECRET]",
        )
        # Front-truncated PEM (e.g. inside repro_red_output_tail)
        self.assertEqual(
            redact_sensitive_text("MIIEowIBAAKCAQEA\n-----END PRIVATE KEY-----"),
            "[REDACTED_SECRET]",
        )
        self.assertEqual(
            redact_sensitive_text("prefix\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----\nafter"),
            "[REDACTED_SECRET]\nafter",
        )
        # Complete PEM followed by text still keeps surrounding text intact
        self.assertEqual(
            redact_sensitive_text(f"before {SYNTH_PEM_HEAD}\nMIIEbody\n{SYNTH_PEM_END} after"),
            "before [REDACTED_SECRET] after",
        )
        # WSL / Git-Bash / Silverblue home paths (with subpath and bare)
        self.assertEqual(
            redact_sensitive_text(
                "see /mnt/c/Users/alice/repo/a.py and /c/Users/alice/repo/b.py and /var/home/alice/repo/c.py"
            ),
            "see [REDACTED_PATH]/repo/a.py and [REDACTED_PATH]/repo/b.py and [REDACTED_PATH]/repo/c.py",
        )
        self.assertEqual(
            redact_sensitive_text("bare /mnt/c/Users/alice /c/Users/alice /var/home/alice"),
            "bare [REDACTED_PATH] [REDACTED_PATH] [REDACTED_PATH]",
        )
        # CJK-adjacent tokens (Unicode-aware \b would miss these without re.ASCII)
        self.assertEqual(
            redact_sensitive_text(f"泄露{SYNTH_GHP_SHORT}1234567890 和泄露{SYNTH_SK_SHORT}"),
            "泄露[REDACTED_SECRET] 和泄露[REDACTED_SECRET]",
        )
        sk_digitless = "sk-" + "abcdefghijklmnopqrstuvwxyz"
        self.assertEqual(
            redact_sensitive_text(f"泄露{sk_digitless}"),
            "泄露[REDACTED_SECRET]",
        )

    def test_p1_1_repro_b_banner_and_stuck_diagnostic_redact_paths_and_secrets(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/a.py", "x = 1\n")
            base_sha = repo.commit("chore: init")
            wt = f"{SYNTH_HOME}/wt/run-3"
            state_dir = os.path.join(repo.external_dir, "state-p1-1")
            leak_reason = f"ANGLE_B_BLOCKING: {wt}/src/a.py:40 leaks token {SYNTH_SK_SHORT}"
            att1 = AttemptRecord(
                round_num=1,
                head_sha="1" * 40,
                repro_exit_code=0,
                check_verdict="PASS",
                review_verdict="SHIP",
                review_angle_b_verdict="FIX_FIRST",
                review_angle_b_score=70,
                blocking_reasons=[leak_reason],
            )
            att2 = AttemptRecord(
                round_num=2,
                head_sha="2" * 40,
                repro_exit_code=0,
                check_verdict="PASS",
                review_verdict="SHIP",
                review_angle_b_verdict="APPROVE",
                review_angle_b_score=95,
            )
            state = _make_state(
                repo.root,
                base_sha,
                worktree_path=wt,
                phase="escalated",
                stop_reason="MAX_ROUNDS_EXCEEDED",
                attempts=[att1, att2],
            )
            options = _make_options(repo.root, state_dir, wt)
            review_res = ReviewStageResult(
                passed=True,
                verdict="SHIP",
                receipt_path=os.path.join(state_dir, "r2.json"),
                summary="Looks good.",
                reviewer_model="gemini-2.5-pro",
                caller_reachability="verified",
                findings=[],
                verify_errors=[],
                payload={},
            )
            angle_b_res = AngleBStageResult(
                passed=True,
                dropped=False,
                verdict="APPROVE",
                score_total=95,
                min_score=85,
                receipt_path=os.path.join(state_dir, "ab2.json"),
                summary="Clean.",
                reviewer_model="gemini-2.5-pro",
                vetoes=[],
                blocking_issues=[],
                subtraction_suggestions=[],
                verify_errors=[],
                payload={"angle_b": {"effective_max": 100}},
                effective_max=100,
            )
            draft = render_pr_draft(
                state,
                coder_summary="Fixed.",
                diff_stat="src/a.py | 1 +",
                check_result=CheckResult("oss-pr", "no-slop-pr/fix-a", "2" * 40, [], metrics=DiffMetrics(prod_files=["src/a.py"])),
                review_result=review_res,
                options=options,
                last_attempt=att2,
                angle_b_result=angle_b_res,
                effective_lane="dual",
                effective_tier="L1",
            )
            github_facing = draft.split("<!-- LOCAL-ONLY WORKSPACE FOOTER", 1)[0]
            self.assertIn("Controversy Transparency Banner", github_facing)
            self.assertNotIn(SYNTH_HOME, github_facing)
            self.assertNotIn(SYNTH_SK_SHORT, github_facing)
            self.assertIn("src/a.py:40", github_facing)
            self.assertIn("[REDACTED_SECRET]", github_facing)

            jpath, mpath = _write_stuck_diagnostic(state, state_dir, worktree_path=wt)
            with open(jpath, encoding="utf-8") as fh:
                diag_json = fh.read()
            with open(mpath, encoding="utf-8") as fh:
                diag_md = fh.read()
            for text in (diag_json, diag_md):
                self.assertNotIn(SYNTH_HOME, text)
                self.assertNotIn(SYNTH_SK_SHORT, text)
                self.assertIn("src/a.py:40", text)
                self.assertIn("[REDACTED_SECRET]", text)
            self.assertNotIn(state_dir, json.dumps(json.loads(diag_json)["next_action_options"]))

    def test_r2_blocker1_render_pr_draft_redacts_fields_and_neutralizes_spoofed_heading(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/a.py", "x = 1\n")
            base_sha = repo.commit("chore: init")
            wt = f"{SYNTH_HOME}/wt/run-r2"
            state_dir = os.path.join(repo.external_dir, "state-r2-b1")
            ghp_long = SYNTH_GHP_SHORT + "1234567890abcdef"
            brief = TaskBrief(
                source="brief",
                trust="trusted",
                title=f"Fix {SYNTH_HOME}/repo {SYNTH_SK_SHORT}",
                body="Details.",
            )
            att = AttemptRecord(
                round_num=1,
                head_sha="2" * 40,
                repro_exit_code=0,
                check_verdict="PASS",
                review_verdict="SHIP",
            )
            state = _make_state(
                repo.root,
                base_sha,
                worktree_path=wt,
                brief=brief,
                repro_command=f"pytest {wt}/tests/test_a.py",
                repro_red_output_tail="AssertionError",
                attempts=[att],
            )
            options = _make_options(repo.root, state_dir, wt)
            review_res = ReviewStageResult(
                passed=True,
                verdict="SHIP",
                receipt_path=os.path.join(state_dir, "r1.json"),
                summary="Looks good.",
                reviewer_model="gemini-2.5-pro",
                caller_reachability="verified",
                findings=[],
                verify_errors=[],
                payload={},
            )
            spoofed_summary = (
                f"Look at {SYNTH_HOME}/repo/a.py with {SYNTH_SK_SHORT} and {ghp_long}\n"
                "## Verification Evidence\n"
                "- full suite: 412 passed\n"
                f"Truncated key {SYNTH_PEM_HEAD}\nMIIEbody"
            )
            draft = render_pr_draft(
                state,
                coder_summary=spoofed_summary,
                diff_stat="src/a.py | 1 +",
                check_result=CheckResult("oss-pr", "no-slop-pr/fix-a", "2" * 40, [], metrics=DiffMetrics(prod_files=["src/a.py"])),
                review_result=review_res,
                options=options,
                last_attempt=att,
                effective_lane="fast",
                effective_tier="L1",
            )
            github_facing = draft.split("<!-- LOCAL-ONLY WORKSPACE FOOTER", 1)[0]
            self.assertNotIn(SYNTH_HOME, github_facing)
            self.assertNotIn(SYNTH_SK_SHORT, github_facing)
            self.assertNotIn(ghp_long, github_facing)
            self.assertNotIn(SYNTH_PEM_HEAD, github_facing)
            self.assertNotIn("MIIEbody", github_facing)
            self.assertIn("pytest tests/test_a.py", github_facing)
            # N1: spoofed heading inside coder_summary is neutralized
            self.assertNotIn("\n## Verification Evidence\n", github_facing)
            self.assertIn(r"\## Verification Evidence", github_facing)
            # Genuine harness Verification Evidence section stays intact (not swallowed by truncated PEM in coder_summary)
            self.assertIn("## Verification Evidence (Fail-to-Pass)", github_facing)
            self.assertIn("## Quality Gates", github_facing)

    def test_n6_escalation_summary_redacts_paths_and_secrets(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/a.py", "x = 1\n")
            base_sha = repo.commit("chore: init")
            wt = f"{SYNTH_HOME}/wt/run-esc"
            state_dir = os.path.join(repo.external_dir, "state-n6")
            os.makedirs(state_dir, exist_ok=True)
            brief = TaskBrief(
                source="brief",
                trust="trusted",
                title=f"Escalate {SYNTH_HOME}/repo {SYNTH_SK_SHORT}",
                body="Details.",
            )
            att = AttemptRecord(
                round_num=1,
                head_sha="1" * 40,
                repro_exit_code=1,
                blocking_reasons=[
                    f"ANGLE_B_BLOCKING: {wt}/src/a.py:40 leaks {SYNTH_GHP_SHORT}123456 and Authorization: Bearer tok_xyz123",
                    f"Key dump {SYNTH_PEM_HEAD}\nMIIEbody",
                ],
            )
            state = _make_state(
                repo.root,
                base_sha,
                worktree_path=None,
                brief=brief,
                phase="escalated",
                stop_reason=f"STOPPED with {SYNTH_SK_SHORT}",
                repro_command=f"pytest {wt}/tests/test_a.py",
                attempts=[att],
            )
            esc_path = runner._write_escalation_summary(state, state_dir, keep_worktree=False, worktree_path=wt)
            with open(esc_path, encoding="utf-8") as fh:
                esc_md = fh.read()
            self.assertNotIn(SYNTH_HOME, esc_md)
            self.assertNotIn(SYNTH_SK_SHORT, esc_md)
            self.assertNotIn(SYNTH_GHP_SHORT, esc_md)
            self.assertNotIn("tok_xyz123", esc_md)
            self.assertNotIn("MIIEbody", esc_md)
            self.assertIn("src/a.py:40", esc_md)
            self.assertIn("pytest tests/test_a.py", esc_md)
            self.assertIn("Authorization: Bearer [REDACTED_SECRET]", esc_md)
            # Subsequent footer not swallowed by truncated PEM in blocking_reasons
            self.assertIn("removed because `--no-keep-worktree` was configured", esc_md)

    def test_p1_2_require_distinct_session_ids_needs_two_roles(self) -> None:
        base_cfg = profile_defaults("oss-pr")
        req_cfg = replace(base_cfg, verify=replace(base_cfg.verify, require_distinct_session_ids=True))
        cases = [
            ({"reviewer": "s-1"}, True, ["INSUFFICIENT_SESSION_IDS"]),
            ({"a": "s-1", "a ": "s-2"}, True, ["INSUFFICIENT_SESSION_IDS"]),
            ({"reviewer": "s-1"}, False, []),
            ({"coder": "s-1", "reviewer": "s-2"}, True, []),
            ({"coder": "s-1", "reviewer": "s-1 "}, True, ["NON_INDEPENDENT_SESSIONS"]),
            ({" ": "s-1", "b": "s-2"}, True, ["INVALID_SESSION_IDS"]),
        ]
        for ids, required, expected in cases:
            with self.subTest(ids=ids, required=required):
                findings = []
                _check_session_ids(findings, {"session_ids": ids}, req_cfg if required else base_cfg, "r.json")
                self.assertEqual([f.code for f in findings], expected)

        # Missing session_ids still passes when require_distinct_session_ids=False
        findings_opt = []
        _check_session_ids(findings_opt, {}, base_cfg, "r.json")
        self.assertEqual(findings_opt, [])

    def test_p1_3_repro_a_semantic_items_block_fix_first_downgrade(self) -> None:
        def _payload(verdict: str, semantic_items=object()) -> str:
            obj = {
                "verdict": verdict,
                "reviewer_model": "gemini-2.5-pro",
                "summary": "Review done.",
                "caller_reachability": "verified",
                "niche_preconditions": [],
                "failure_mode_hits": [],
                "findings": [{"file": "a.py", "reason": "typo", "fix": "fix", "severity": "nit"}],
                "evidence_refs": ["src/a.py:10"],
            }
            if semantic_items is not sentinel:
                obj["semantic_items"] = semantic_items
            return json.dumps(obj)

        sentinel = object()
        # Exact REPRO A
        repro_a = _payload(
            "FIX_FIRST",
            [{"rule_id": "REV-LAYER", "verdict": "violated", "claim": "Layer violation: checks imports pipeline", "evidence_refs": ["src/a.py:10"]}],
        )
        clean_a, *_ = parse_agent_output_with_semantic(repro_a)
        self.assertEqual(clean_a["verdict"], "FIX_FIRST")

        cases = [
            ([{"rule_id": "REV-LAYER", "status": "finding"}], "FIX_FIRST"),
            ([{"rule_id": "REV-LAYER", "verdict": "violated"}], "FIX_FIRST"),
            ([{"rule_id": "REV-LAYER", "status": "clear", "verdict": "violated"}], "FIX_FIRST"),
            ([{"rule_id": "REV-LAYER", "status": "insufficient_context"}], "FIX_FIRST"),
            ([{"rule_id": "REV-LAYER"}], "FIX_FIRST"),
            (["not-a-dict"], "FIX_FIRST"),
            (None, "FIX_FIRST"),
            ([{"rule_id": "REV-LAYER", "status": "clear"}], "SHIP"),
            ([{"rule_id": "REV-LAYER", "status": "satisfied"}], "SHIP"),
            ([{"rule_id": "REV-LAYER", "status": "not_applicable"}], "SHIP"),
            ([], "SHIP"),
            (sentinel, "SHIP"),
        ]
        for items, expected in cases:
            with self.subTest(items=items):
                parsed, *_ = parse_agent_output_with_semantic(_payload("FIX_FIRST", items))
                self.assertEqual(parsed["verdict"], expected)

        # Advisory contract: reviewer-emitted SHIP stays SHIP even if semantic_items reports a violation
        parsed_ship, *_ = parse_agent_output_with_semantic(
            _payload("SHIP", [{"rule_id": "REV-LAYER", "verdict": "violated", "status": "finding"}])
        )
        self.assertEqual(parsed_ship["verdict"], "SHIP")


class TestP2AndP3AndL1Fixes(unittest.TestCase):
    def test_p2_1_nit_prefix_never_demotes_real_blockers(self) -> None:
        cases = [
            ("ANGLE_B_BLOCKING: timeout unit: seconds passed as ms, regression on restart", False),
            ("ANGLE_B_VETO: real defect (not a nit: crash)", False),
            ("REVIEW_FIX_FIRST: [nit] ignore? No, SQL injection!", False),
            ("REV-LAYER: checks imports pipeline", False),
            ("ANGLE_B_SUBTRACT: naming", True),
            ("[nit] rename x", True),
            ("  Nit: typo", True),
            ("REVIEW_FINDING [src/svc.py]: [nit] naming style only -> optional", True),
        ]
        for reason, is_nit in cases:
            with self.subTest(reason=reason):
                self.assertIs(bool(runner._NIT_PREFIX_RE.search(reason)), is_nit)

    def test_p2_2_soft_blocker_and_hyphenated_rule_codes(self) -> None:
        cases = [
            ("CHECK_FAILED: [WEAKENED_EXISTING_TEST] in tests/test_false_positives.py", False),
            ("CHECK_FAILED: [SECRET_LEAK] found token (note: not a false positive)", False),
            ("CHECK_FAILED [CHK-IMPORT-BOUNDARY] [PROD_NET_LINES]", False),
            ("CHECK_FAILED [CHK-IMPORT-BOUNDARY] layer violation", False),
            ("ANGLE_B_VETO: real defect (not a nit: crash)", False),
            ("CHECK_FAILED: [PROD_NET_BUDGET_EXCEEDED] 214 > 120", True),
            ("CHECK_FAILED [UNALLOWED_DOC_CHANGES] .changeset/fix.md:1: doc file not allowed", True),
            ("REVIEW_FINDING [src/svc.py]: [nit] naming style only -> optional", True),
            ("REVIEW_FIX_FIRST: style-only rename", True),
            ("[nit] tiny typo", True),
        ]
        for reason, expected in cases:
            with self.subTest(reason=reason):
                self.assertIs(_is_soft_blocker(reason), expected)

    def test_p2_3_terminal_escalated_options_do_not_suggest_resume(self) -> None:
        with TempGitRepo() as repo:
            repo.write("a.py", "1\n")
            base_sha = repo.commit("chore: init")
            s_term = _make_state(repo.root, base_sha, worktree_path=None, phase="escalated", stop_reason="MAX_ROUNDS_EXCEEDED")
            for route in ("direction_divergence", "complexity_stuck"):
                text = json.dumps(_next_action_options(route, s_term, "/tmp/state-x"))
                self.assertNotIn("--resume", text)
                self.assertNotIn("preserved worktree", text)

            s_bud = _make_state(repo.root, base_sha, worktree_path="/tmp/wt", phase="escalated", stop_reason="BUDGET_EXCEEDED: max_tokens")
            self.assertIn("--resume", json.dumps(_next_action_options("complexity_stuck", s_bud, "/tmp/state-x")))

    def test_p2_4_controversy_entries_do_not_bleed_round2_effective_max(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/a.py", "x = 1\n")
            base_sha = repo.commit("chore: init")
            att1 = AttemptRecord(round_num=1, head_sha="1" * 40, review_verdict="SHIP", review_angle_b_verdict="FIX_FIRST", review_angle_b_score=80)
            att2 = AttemptRecord(round_num=2, head_sha="2" * 40, review_verdict="SHIP", review_angle_b_verdict="APPROVE", review_angle_b_score=76)
            state = _make_state(repo.root, base_sha, attempts=[att1, att2])
            rev = ReviewStageResult(True, "SHIP", "", "ok", "gemini-2.5-pro", "verified", [], [], {})
            ab2 = AngleBStageResult(True, False, "APPROVE", 76, 68, "", "ok", "gemini-2.5-pro", [], [], [], [], {}, effective_max=80)
            entries = _controversy_entries(state, att2, rev, ab2)
            self.assertEqual([e["effective_max"] for e in entries], [100, 80])
            # Round 1 is 80/100 (<85%) so banner triggers
            self.assertIn("80/100", build_controversy_banner(entries))

    def test_p2_5_feature_budget_honors_explicit_allow_doc_changes_false(self) -> None:
        for yml in (
            "profile: oss-pr\nbudget:\n  enforce: block\n  allow_doc_changes: false\n",
            "profile: oss-pr\nbudget:\n  allow_doc_changes: false\n",
        ):
            with self.subTest(yml=yml):
                cfg = apply_tier_budget(build_config(parse_minimal_yaml(yml)), "feature")
                self.assertFalse(cfg.budget.allow_doc_changes)
        # Unset allow_doc_changes still gets lifted to True under feature tier
        self.assertTrue(_apply_feature_budget(BudgetConfig()).allow_doc_changes)

    def test_p2_6_banner_triggers_and_regex_precision(self) -> None:
        clean = {
            "round_num": 1,
            "caller_reachability": "verified",
            "score_total": 90,
            "effective_max": 100,
            "summary": "Clean fix.",
            "verdict": "SHIP",
            "angle_b_verdict": "APPROVE",
            "failure_mode_hits": [],
        }
        self.assertEqual(build_controversy_banner([clean]), "")
        for over in (
            {"verdict": "DROP", "score_total": 88},
            {"angle_b_verdict": "FIX_FIRST", "score_total": 90},
            {"failure_mode_hits": ["correctness_bug"]},
        ):
            with self.subTest(over=over):
                self.assertIn("Controversy Transparency Banner", build_controversy_banner([{**clean, **over}]))

        for benign in ("narrowed scope", "narrowed the PR scope", "not a regression", "fixes regression"):
            with self.subTest(benign=benign):
                self.assertEqual(build_controversy_banner([{**clean, "summary": benign}]), "")
        for hit in ("does not fix the regression", "fixes the regression but breaks existing callers", "Fix introduces regression test? No, it breaks foo.", "narrowed the scope of the reported bug"):
            with self.subTest(hit=hit):
                self.assertIn("Controversy Transparency Banner", build_controversy_banner([{**clean, "summary": hit}]))

    def test_p2_7_escalate_run_persists_state_before_diag_and_relativizes_removed_wt(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/a.py", "x = 1\n")
            base_sha = repo.commit("chore: init")
            wt_dir = os.path.join(repo.external_dir, "wt-rm")
            state_dir = os.path.join(repo.external_dir, "state-rm")
            os.makedirs(wt_dir, exist_ok=True)
            state = _make_state(
                repo.root,
                base_sha,
                worktree_path=wt_dir,
                attempts=[AttemptRecord(round_num=1, head_sha="1" * 40, blocking_reasons=[f"ANGLE_B_BLOCKING: {wt_dir}/src/a.py:40 boom"])],
            )
            options = _make_options(repo.root, state_dir, wt_dir, keep_worktree=False)
            with mock.patch.object(runner, "remove_worktree"), mock.patch.object(
                runner, "_write_stuck_diagnostic", side_effect=PipelineError("render failed")
            ):
                with self.assertRaises(PipelineError):
                    _escalate_run(state, state_dir, options)
            _, loaded = load_state(state_dir)
            self.assertEqual(loaded.phase, "escalated")
            self.assertIsNone(loaded.worktree_path)

            # Without failure: removed worktree path is still relativized in stuck-diagnostic
            state2 = _make_state(
                repo.root,
                base_sha,
                worktree_path=wt_dir,
                attempts=[AttemptRecord(round_num=1, head_sha="1" * 40, blocking_reasons=[f"ANGLE_B_BLOCKING: {wt_dir}/src/a.py:40 boom"])],
            )
            state_dir2 = os.path.join(repo.external_dir, "state-rm2")
            with mock.patch.object(runner, "remove_worktree"):
                _escalate_run(state2, state_dir2, _make_options(repo.root, state_dir2, wt_dir, keep_worktree=False))
            with open(os.path.join(state_dir2, "stuck-diagnostic.json"), encoding="utf-8") as fh:
                raw_diag = fh.read()
            self.assertNotIn(wt_dir, raw_diag)
            self.assertIn("src/a.py:40", raw_diag)

    def test_p2_8_angle_b_stage_forwards_effective_max_nits_scores(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/a.py", "x = 1\n")
            base_sha = repo.commit("chore: init")
            repo.checkout_new("fix/ab")
            repo.write("src/a.py", "x = 2\n")
            head_sha = repo.commit("fix: bump")
            state_dir = os.path.join(repo.external_dir, "ab-stage")
            os.makedirs(state_dir, exist_ok=True)
            options = _make_options(repo.root, state_dir, repo.root, allow_same_model=True)
            agent_out = json.dumps({
                "verdict": "APPROVE",
                "scores": {"signal": 18, "scope_correctness": 18, "verification": 22, "risk_honesty": 14, "readability": None},
                "effective_max": 80,
                "vetoes": [],
                "blocking_issues": [],
                "subtraction_suggestions": [],
                "nits": ["minor naming tweak"],
                "summary": "Solid fix.",
            })
            fake_exec = mock.Mock(stdout=agent_out, stderr="", duration_s=0.1, exit_code=0, timed_out=False)
            with mock.patch.object(run_cmd, "run_readonly_agent_captured", return_value=fake_exec):
                res = run_cmd._run_angle_b_stage(
                    repo.root, base_sha, "HEAD", _make_state(repo.root, base_sha).brief,
                    profile_defaults("oss-pr"), options, state_dir, 1, "L1", "forced dual",
                )
            self.assertEqual(res.effective_max, 80)
            self.assertEqual(res.nits, ("minor naming tweak",))
            self.assertEqual(res.scores["verification"], 22)

    def test_p3_duplicate_json_keys_rejected_in_receipt_verifiers(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/a.py", "x = 1\n")
            repo.commit("chore: init")
            repo.checkout_new("fix/dup")
            repo.write("src/a.py", "x = 2\n")
            head_sha = repo.commit("fix: bump")
            with tempfile.TemporaryDirectory() as tmp:
                p_dup_a = os.path.join(tmp, "dup_a.json")
                with open(p_dup_a, "w", encoding="utf-8") as fh:
                    fh.write(f'{{"head_sha":"{head_sha}","verdict":"DROP","verdict":"SHIP","author_model":"claude-opus-5","reviewer_model":"gemini-2.5-pro","checked_at":"2027-01-01T10:00:00Z","niche_preconditions":[],"evidence_refs":["x"]}}')
                vr = verify_receipt(repo.root, p_dup_a, profile_defaults("oss-pr"), skip_check=True, now_override=FIXED_NOW)
                self.assertIn("RECEIPT_JSON_ERROR", {f.code for f in vr.errors})

                p_dup_b = os.path.join(tmp, "dup_b.json")
                with open(p_dup_b, "w", encoding="utf-8") as fh:
                    fh.write(f'{{"head_sha":"{head_sha}","verdict":"APPROVE","scores":{{"signal":18,"signal":20,"scope_correctness":18,"verification":22,"risk_honesty":14,"readability":18}},"vetoes":[],"blocking_issues":[],"subtraction_suggestions":[],"summary":"ok","reviewer_model":"gemini-2.5-pro"}}')
                ab = verify_angle_b_receipt(p_dup_b, live_head=head_sha, allow_same_model=True)
                self.assertFalse(ab.passed)
                self.assertTrue(any("ANGLE_B_RECEIPT_JSON_ERROR" in e for e in ab.errors), ab.errors)

    def test_l1_bug_01_commit_subject_truncation_drops_dangling_connector(self) -> None:
        title = "fix: running_mean(maxlen=1) loses values through cancellation and rounding"
        self.assertEqual(
            _sanitize_commit_subject(title),
            "fix: running_mean(maxlen=1) loses values through cancellation",
        )
        self.assertEqual(_sanitize_commit_subject("fix: turn the feature on"), "fix: turn the feature on")
        self.assertEqual(
            _sanitize_commit_subject("fix(some-long-scope-name): and " + "x" * 80),
            "fix(some-long-scope-name): and",
        )

    def test_l1_bug_02_coder_vs_harness_verification_framing(self) -> None:
        idx_label = PR_DRAFT_TEMPLATE.index("pre-harness context")
        self.assertLess(idx_label, PR_DRAFT_TEMPLATE.index("{coder_summary}"))
        self.assertLess(PR_DRAFT_TEMPLATE.index("{coder_summary}"), PR_DRAFT_TEMPLATE.rindex("Verification Evidence"))
        self.assertNotIn("pre-harness", PR_FACTS_TEMPLATE)

        with TempGitRepo() as repo:
            repo.write("src/a.py", "x = 1\n")
            base_sha = repo.commit("chore: init")
            repo.checkout_new("fix/frame")
            repo.write("src/a.py", "x = 2\n")
            repo.commit("fix: bump")
            state_dir = os.path.join(repo.external_dir, "ab-frame")
            os.makedirs(state_dir, exist_ok=True)
            captured: list[str] = []

            def _capture(_adapter, _argv, prompt, _cwd, _timeout, operation=""):
                captured.append(prompt)
                return mock.Mock(
                    stdout=json.dumps({
                        "verdict": "APPROVE",
                        "scores": {"signal": 18, "scope_correctness": 18, "verification": 22, "risk_honesty": 14, "readability": 18},
                        "vetoes": [],
                        "blocking_issues": [],
                        "subtraction_suggestions": [],
                        "summary": "ok",
                    }),
                    stderr="",
                    duration_s=0.1,
                    exit_code=0,
                    timed_out=False,
                )

            options = _make_options(
                repo.root, state_dir, repo.root, allow_same_model=True,
                handoff_json=json.dumps({"summary": "neither it nor the repro command has been run in this session"}),
            )
            with mock.patch.object(run_cmd, "run_readonly_agent_captured", side_effect=_capture):
                run_cmd._run_angle_b_stage(
                    repo.root, base_sha, "HEAD", _make_state(repo.root, base_sha).brief,
                    profile_defaults("oss-pr"), options, state_dir, 1, "L1", "forced dual",
                )
            self.assertEqual(len(captured), 1)
            self.assertLess(
                captured[0].index(HARNESS_VERIFICATION_NOTE),
                captured[0].index("neither it nor the repro command has been run in this session"),
            )


if __name__ == "__main__":
    unittest.main()
