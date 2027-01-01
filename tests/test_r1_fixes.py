"""Targeted zero-network regression tests for Round-1 audit fixes (B1-B5, H1-H4, Val-B UX 1-3)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

from tests.helpers import TempGitRepo

from no_slop_pr.agent_runner import ADAPTERS, CODING_ADAPTERS
from no_slop_pr.checks import classify_file
from no_slop_pr.cli import main
from no_slop_pr.models import AgentError, RunState, StageUsage, TaskBrief
from no_slop_pr.pipeline.guards import verify_angle_b_receipt
from no_slop_pr.pipeline.hydrate import _norm_posix, hydrate_context
from no_slop_pr.pipeline.runner import _sanitize_commit_subject
from no_slop_pr.pipeline.usage import UsageLedger, parse_usage_from_output


def _write_exec(path: str, body: str) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("#!/usr/bin/env python3\n" + body)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
    return path


def _triage_json(tier: str = "L1") -> dict[str, object]:
    return {
        "verdict": "GO",
        "caller_reachability": "verified",
        "complexity_tier": tier,
        "niche_preconditions": [],
        "risk_flags": [],
        "summary": "Confirmed localized bug.",
        "evidence_refs": ["src/svc.py:1"],
        "minimal_fix_plan": "Apply minimal fix in src/svc.py.",
        "reviewer_model": "gemini-2.5-pro",
    }


def _review_json(verdict: str = "SHIP", reviewer_model: str = "gemini-2.5-pro") -> dict[str, object]:
    return {
        "verdict": verdict,
        "caller_reachability": "verified",
        "niche_preconditions": [],
        "failure_mode_hits": [],
        "evidence_refs": ["src/svc.py:1"],
        "findings": [] if verdict == "SHIP" else [{"file": "src/svc.py", "line": 1, "reason": "bad", "fix": "fix it"}],
        "summary": f"Review {verdict}.",
        "reviewer_model": reviewer_model,
    }


def _scores_for_total(total: int) -> dict[str, int]:
    rem = max(0, min(100, total))
    out: dict[str, int] = {}
    for key, cap in (("signal", 20), ("scope_correctness", 20), ("verification", 25), ("risk_honesty", 15), ("readability", 20)):
        take = min(rem, cap)
        out[key] = take
        rem -= take
    return out


def _angle_b_json(
    verdict: str = "APPROVE",
    score: int = 92,
    reviewer_model: str = "gemini-2.5-pro",
) -> dict[str, object]:
    return {
        "verdict": verdict,
        "scores": _scores_for_total(score),
        "score_total": score,
        "vetoes": [],
        "blocking_issues": [] if verdict == "APPROVE" else ["simplify"],
        "subtraction_suggestions": [],
        "summary": f"Angle B {verdict} {score}/100.",
        "reviewer_model": reviewer_model,
    }


class TestR1Fixes(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = TempGitRepo().__enter__()
        self.addCleanup(self.repo.__exit__, None, None, None)
        self.repo.write("src/svc.py", "def parse(v):\n    return v.strip()\n")
        self.repo.write("tests/test_svc.py", "def test_ok():\n    assert True\n")
        self.base_sha = self.repo.commit("chore: init")
        self.brief_path = self.repo.write_external(
            "brief.md",
            "---\ntitle: Fix parse None handling\ntrust: trusted\n---\n\nHandling None in src/svc.py raises AttributeError.\n",
        )
        self.bin_dir = os.path.join(self.repo.external_dir, "bin")
        os.makedirs(self.bin_dir, exist_ok=True)

    def _run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["run", "--repo", self.repo.root, "--base", "main", *argv])
        return code, out.getvalue(), err.getvalue()

    def _read_jsonl(self, path: str) -> list[dict[str, object]]:
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def _make_coder(self, name: str, added_lines: int = 1, tokens_in: int = 100, cost: float = 0.01) -> tuple[str, str]:
        log = os.path.join(self.repo.external_dir, f"{name}.jsonl")
        extra = "\n".join(f"LINE_{i} = {i}" for i in range(max(0, added_lines - 1)))
        body_py = (
            "def parse(v):\n    return '' if v is None else v.strip()\n"
            + (extra + "\n" if extra else "")
        )
        script = _write_exec(
            os.path.join(self.bin_dir, name),
            f"""
import json, sys
prompt = sys.stdin.read()
with open({log!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"stage": "fix"}}) + "\\n")
with open("src/svc.py", "w", encoding="utf-8") as fh:
    fh.write({body_py!r})
sys.stdout.write(json.dumps({{
    "type": "result",
    "result": json.dumps({{"summary": "Fixed parse None handling."}}),
    "usage": {{"input_tokens": {tokens_in}, "output_tokens": 50, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}},
    "total_cost_usd": {cost!r},
}}))
""",
        )
        return script, log

    def _make_reviewer(
        self,
        name: str,
        *,
        triage_tier: str = "L1",
        triage_tokens: int = 100,
        review_tokens: int = 100,
        angle_b_tokens: int = 100,
        triage_exit: int = 0,
        review_raw_result: str | None = None,
        angle_b_raw_result: str | None = None,
        reviewer_model: str = "gemini-2.5-pro",
        omit_cost: bool = False,
        triage_boat_stderr: str = "",
    ) -> tuple[str, str]:
        log = os.path.join(self.repo.external_dir, f"{name}.jsonl")
        triage_res = json.dumps(_triage_json(triage_tier))
        rev_res = review_raw_result if review_raw_result is not None else json.dumps(_review_json("SHIP", reviewer_model))
        ab_res = angle_b_raw_result if angle_b_raw_result is not None else json.dumps(_angle_b_json("APPROVE", 92, reviewer_model))
        cost_line = "" if omit_cost else '"total_cost_usd": 0.01,'
        script = _write_exec(
            os.path.join(self.bin_dir, name),
            f"""
import json, sys
prompt = sys.stdin.read()
if "=== BEGIN CANDIDATE ===" in prompt:
    kind = "triage"
    toks = {triage_tokens}
    payload = {triage_res!r}
    rc = {triage_exit}
    err_txt = {triage_boat_stderr!r}
elif "score_total" in prompt:
    kind = "angle_b"
    toks = {angle_b_tokens}
    payload = {ab_res!r}
    rc = 0
    err_txt = ""
else:
    kind = "review"
    toks = {review_tokens}
    payload = {rev_res!r}
    rc = 0
    err_txt = ""
with open({log!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"kind": kind}}) + "\\n")
if err_txt:
    sys.stderr.write(err_txt)
if rc != 0:
    sys.exit(rc)
sys.stdout.write(json.dumps({{
    "type": "result",
    "result": payload,
    "usage": {{"input_tokens": toks, "output_tokens": 50, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}},
    {cost_line}
}}))
""",
        )
        return script, log

    def test_b1_phase4e_and_phase5_auto_promote_36_to_70_line_l2_on_oss_pr(self) -> None:
        # 1. Default oss-pr + --review-lane auto + triage L1 + 38 net prod lines -> promotes to L2 check & dual lane!
        coder_38, _ = self._make_coder("b1-cod-38", added_lines=39)
        rev_auto, rev_auto_log = self._make_reviewer("b1-rev-auto", triage_tier="L1")
        sdir_auto = os.path.join(self.repo.external_dir, "s-b1-auto")
        code, out, err = self._run_cli(
            "--brief", self.brief_path, "--profile", "oss-pr", "--skip-repro", "--review-lane", "auto",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder_38), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_auto), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_auto, "--json",
        )
        self.assertEqual(code, 0, out + err)
        st = json.loads(out)["state"]
        self.assertEqual(st["phase"], "completed")
        self.assertEqual(st["review_lane_used"], "dual")
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_auto_log)], ["triage", "review", "angle_b"])

        # 2. --review-lane fast does NOT auto-promote size-based L2 above 35 lines
        block_cfg = self.repo.write_external("block.yml", "profile: oss-pr\nbudget:\n  enforce: block\n")
        rev_fast, rev_fast_log = self._make_reviewer("b1-rev-fast", triage_tier="L1")
        sdir_fast = os.path.join(self.repo.external_dir, "s-b1-fast")
        code_f, out_f, err_f = self._run_cli(
            "--brief", self.brief_path, "--config", block_cfg, "--skip-repro", "--review-lane", "fast",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder_38), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_fast), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_fast, "--json",
        )
        self.assertEqual(code_f, 1, out_f + err_f)
        st_f = json.loads(out_f)["state"]
        self.assertEqual(st_f["phase"], "escalated")
        self.assertIn("PROD_NET_BUDGET_EXCEEDED", " ".join(st_f["attempts"][0]["blocking_reasons"]))
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_fast_log)], ["triage"])

        # 3. Stricter repo cap (<35) is preserved even under --review-lane auto
        cfg_path = self.repo.write_external("strict.yml", "profile: oss-pr\nbudget:\n  max_prod_net_lines: 20\n")
        coder_25, _ = self._make_coder("b1-cod-25", added_lines=26)
        rev_strict, _ = self._make_reviewer("b1-rev-strict", triage_tier="L1")
        code_s, out_s, _ = self._run_cli(
            "--brief", self.brief_path, "--config", cfg_path, "--skip-repro", "--review-lane", "auto",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder_25), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_strict), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", os.path.join(self.repo.external_dir, "s-b1-strict"), "--json",
        )
        self.assertEqual(code_s, 1)
        self.assertIn("PROD_NET_BUDGET_EXCEEDED", " ".join(json.loads(out_s)["state"]["attempts"][0]["blocking_reasons"]))

        # 4. >70 net prod lines still blocked under L2 auto-promotion
        coder_73, _ = self._make_coder("b1-cod-73", added_lines=74)
        code_73, out_73, _ = self._run_cli(
            "--brief", self.brief_path, "--config", block_cfg, "--skip-repro", "--review-lane", "auto",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder_73), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_strict), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", os.path.join(self.repo.external_dir, "s-b1-73"), "--json",
        )
        self.assertEqual(code_73, 1)
        self.assertIn("PROD_NET_BUDGET_EXCEEDED", " ".join(json.loads(out_73)["state"]["attempts"][0]["blocking_reasons"]))

        # 5. Phase 5 verified resume with 38 net prod lines on default oss-pr + --review-lane auto
        sdir_v = os.path.join(self.repo.external_dir, "s-b1-verified")
        code_v1, out_v1, err_v1 = self._run_cli(
            "--brief", self.brief_path, "--profile", "oss-pr", "--skip-repro", "--review-lane", "auto",
            "--max-tokens", "500",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder_38), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_auto), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_v, "--json",
        )
        self.assertEqual(code_v1, 1, out_v1 + err_v1)
        st_v1 = json.loads(out_v1)["state"]
        self.assertEqual(st_v1["last_completed_phase"], "verified")
        out_v2, err_v2 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_v2), contextlib.redirect_stderr(err_v2):
            code_v2 = main(["run", "--resume", sdir_v, "--max-tokens", "100000", "--json"])
        self.assertEqual(code_v2, 0, out_v2.getvalue() + err_v2.getvalue())
        self.assertEqual(json.loads(out_v2.getvalue())["state"]["phase"], "completed")

    def test_b2_hydrate_blocks_secrets_reads_base_sha_and_skips_unborn(self) -> None:
        # Git repo: clean committed src/svc.py vs dirty edit + untracked/gitignored secrets
        self.repo.write(".gitignore", ".env\nconfig/secrets.yml\n")
        self.repo.commit("chore: add gitignore")
        base_sha = self.repo.head_sha()
        self.repo.write(".env", "API_TOKEN=ROOT_DOTENV_LEAK\n")
        self.repo.write("config/secrets.yml", "password: CONFIG_SECRET_LEAK\n")
        self.repo.write("local_secrets.json", '{"key": "UNTRACKED_SECRET_LEAK"}\n')
        self.repo.write("src/svc.py", "def parse(v):\n    return 'DIRTY_EDIT_LEAK'\n")
        os.symlink(os.path.join(self.repo.root, "src", "svc.py"), os.path.join(self.repo.root, "sym_tracked.py"))

        brief = TaskBrief(
            source="brief",
            trust="untrusted",
            title="Issue mentioning secrets",
            body=(
                'Traceback:\n  File ".env", line 1, in <module>\n'
                'Also check config/secrets.yml, local_secrets.json, sym_tracked.py, and ./src/svc.py.\n'
            ),
        )
        res = hydrate_context(self.repo.root, brief, base_ref=base_sha)
        self.assertEqual(res.files_included, ["src/svc.py"])
        for leak in ("ROOT_DOTENV_LEAK", "CONFIG_SECRET_LEAK", "UNTRACKED_SECRET_LEAK", "DIRTY_EDIT_LEAK"):
            self.assertNotIn(leak, res.context_block)
        self.assertIn("return v.strip()", res.context_block)

        # Non-git temp directory still blocks secret/env dotfiles & filenames
        with tempfile.TemporaryDirectory(prefix="no-slop-pr-nongit-") as tmp:
            for fname in (".env", ".env.local", "server.pem", "priv.key", "id_rsa", "id_ed25519", "my_secret.txt", "credentials.json", "cert.p12", "cert.pfx"):
                with open(os.path.join(tmp, fname), "w", encoding="utf-8") as fh:
                    fh.write(f"LEAK_{fname}\n")
            os.makedirs(os.path.join(tmp, "src"))
            with open(os.path.join(tmp, "src", "ok.py"), "w", encoding="utf-8") as fh:
                fh.write("def ok_fn():\n    return 1\n")
            ng_brief = TaskBrief(
                source="brief",
                trust="untrusted",
                title="Non-git secret probe",
                body=(
                    'File ".env", line 1\n'
                    ".env.local server.pem priv.key id_rsa id_ed25519 my_secret.txt "
                    "credentials.json cert.p12 cert.pfx ./src/ok.py"
                ),
            )
            ng_res = hydrate_context(tmp, ng_brief)
            self.assertEqual(ng_res.files_included, ["src/ok.py"])
            self.assertNotIn("LEAK_", ng_res.context_block)

        # Unborn git repo (0 commits) fails closed without reading untracked files
        with tempfile.TemporaryDirectory(prefix="no-slop-pr-unborn-") as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True)
            with open(os.path.join(tmp, "app.py"), "w", encoding="utf-8") as fh:
                fh.write("UNBORN_SECRET = 1\n")
            ub_res = hydrate_context(tmp, TaskBrief(source="brief", trust="untrusted", title="Check app.py", body="app.py"))
            self.assertEqual(ub_res.files_included, [])
            self.assertNotIn("UNBORN_SECRET", ub_res.context_block)

    def test_b3_failed_and_malformed_stages_record_usage_and_stop_budget(self) -> None:
        self.assertIsNone(AgentError("plain").usage)

        # 1. Angle A returns malformed verdict inside 900k-token Claude JSON envelope -> stops Round 1 with BUDGET_EXCEEDED!
        coder, cod_log = self._make_coder("b3-cod")
        rev_bad, _ = self._make_reviewer("b3-rev-bad", review_raw_result="NOT_VALID_REVIEW_JSON", review_tokens=900_000)
        sdir = os.path.join(self.repo.external_dir, "s-b3-review")
        code, out, err = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--max-tokens", "500000", "--max-rounds", "2",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_bad), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code, 1, out + err)
        st = json.loads(out)["state"]
        self.assertEqual(st["phase"], "escalated")
        self.assertTrue(st["stop_reason"].startswith("BUDGET_EXCEEDED"))
        self.assertEqual(len(self._read_jsonl(cod_log)), 1)
        rev_entries = [u for u in st["usage_ledger"] if u["stage"] == "review"]
        self.assertEqual(len(rev_entries), 1)
        self.assertGreaterEqual(rev_entries[0]["input_tokens"], 900_000)
        self.assertEqual(st["pending_round"]["substage"], "fix_committed")

        # 2. Triage exits non-zero with BOAT_CLAUDE_USAGE_JSON on stderr -> records usage and triggers BUDGET_EXCEEDED
        boat_line = (
            "BOAT_CLAUDE_USAGE_JSON: "
            + json.dumps({
                "input_tokens": 600_000,
                "output_tokens": 100,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "total_tokens": 600_100,
                "cost_usd": 1.25,
            })
            + "\n"
        )
        rev_tf, _ = self._make_reviewer("b3-rev-tf", triage_exit=1, triage_boat_stderr=boat_line)
        code_t, out_t, _ = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--max-tokens", "500000",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_tf), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", os.path.join(self.repo.external_dir, "s-b3-triage"), "--json",
        )
        self.assertEqual(code_t, 1)
        st_t = json.loads(out_t)["state"]
        self.assertTrue(st_t["stop_reason"].startswith("BUDGET_EXCEEDED"))
        self.assertEqual(st_t["usage_ledger"][0]["source"], "boat_json")
        self.assertEqual(st_t["usage_ledger"][0]["total_tokens"], 600_100)

        # 3. Angle B returns malformed verdict with 700k tokens -> records usage & preserves angle_a_passed checkpoint
        rev_ab_bad, _ = self._make_reviewer("b3-rev-ab-bad", angle_b_raw_result="BAD_ANGLE_B", angle_b_tokens=700_000)
        code_b, out_b, _ = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--review-lane", "dual",
            "--max-tokens", "500000", "--max-rounds", "2",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_ab_bad), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", os.path.join(self.repo.external_dir, "s-b3-ab"), "--json",
        )
        self.assertEqual(code_b, 1)
        st_b = json.loads(out_b)["state"]
        self.assertTrue(st_b["stop_reason"].startswith("BUDGET_EXCEEDED"))
        self.assertEqual(st_b["pending_round"]["substage"], "angle_a_passed")
        self.assertTrue(any(u["stage"] == "review_angle_b" and u["input_tokens"] >= 700_000 for u in st_b["usage_ledger"]))

    def test_b4_max_cost_usd_fails_closed_and_builtin_adapters_emit_json(self) -> None:
        # Unknown cost fails closed
        ledger_none = UsageLedger([StageUsage(stage="triage", input_tokens=100, output_tokens=50, total_tokens=150, cost_usd=None)])
        reason = ledger_none.check_budget(max_cost_usd=10.0)
        self.assertIsNotNone(reason)
        self.assertIn("cost telemetry unavailable", reason or "")

        # Mixed known + unknown cost ALSO fails closed
        ledger_mixed = UsageLedger([
            StageUsage(stage="triage", total_tokens=100, cost_usd=0.01),
            StageUsage(stage="fix", round_num=1, total_tokens=200, cost_usd=None),
        ])
        self.assertIn("cost telemetry unavailable", ledger_mixed.check_budget(max_cost_usd=10.0) or "")

        # End-to-end CLI fails closed with --max-cost-usd when stage omits cost
        coder, _ = self._make_coder("b4-cod")
        rev_nocost, _ = self._make_reviewer("b4-rev-nocost", omit_cost=True)
        code, out, _ = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--max-cost-usd", "50.0",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_nocost), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", os.path.join(self.repo.external_dir, "s-b4-nocost"), "--json",
        )
        self.assertEqual(code, 1)
        self.assertIn("cost telemetry unavailable", json.loads(out)["state"]["stop_reason"])

        # All 6 built-in adapters request structured JSON output
        for registry in (ADAPTERS, CODING_ADAPTERS):
            for name in ("claude", "codex", "gemini"):
                argv = registry[name].argv("m1", None)
                has_json = ("--json" in argv) or ("--output-format" in argv and "json" in argv)
                self.assertTrue(has_json, f"{name} adapter missing JSON output flag: {argv}")

    def test_b5_mid_round_budget_resume_skips_completed_fix_and_angle_a(self) -> None:
        coder, cod_log = self._make_coder("b5-cod", tokens_in=400)
        rev, rev_log = self._make_reviewer("b5-rev", triage_tokens=200, review_tokens=400, angle_b_tokens=200)
        sdir = os.path.join(self.repo.external_dir, "s-b5-dual")

        # Triage(250) + Fix(450) + AngleA(450) = 1150 -> pre-AngleB budget check trips at max_tokens=1000!
        code1, out1, err1 = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--review-lane", "dual", "--max-tokens", "1000",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code1, 1, out1 + err1)
        st1 = json.loads(out1)["state"]
        self.assertEqual(st1["phase"], "escalated")
        self.assertTrue(st1["stop_reason"].startswith("BUDGET_EXCEEDED"))
        self.assertEqual(st1["pending_round"]["substage"], "angle_a_passed")
        self.assertEqual(len(self._read_jsonl(cod_log)), 1)
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_log)], ["triage", "review"])

        # Resume with higher budget -> runs ONLY Angle B (coder & Angle A NOT re-run!)
        out2, err2 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
            code2 = main(["run", "--resume", sdir, "--max-tokens", "100000", "--json"])
        self.assertEqual(code2, 0, out2.getvalue() + err2.getvalue())
        st2 = json.loads(out2.getvalue())["state"]
        self.assertEqual(st2["phase"], "completed")
        self.assertIsNone(st2["pending_round"])
        self.assertEqual(len(self._read_jsonl(cod_log)), 1)
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_log)], ["triage", "review", "angle_b"])

        # Dirty worktree on pending_round resume fails closed (exit 2)
        sdir_dirty = os.path.join(self.repo.external_dir, "s-b5-dirty")
        code_d1, out_d1, _ = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--review-lane", "dual", "--max-tokens", "1000",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_dirty, "--json",
        )
        self.assertEqual(code_d1, 1)
        wt = json.loads(out_d1)["state"]["worktree_path"]
        with open(os.path.join(wt, "dirty.txt"), "w", encoding="utf-8") as fh:
            fh.write("tamper\n")
        out_d2, err_d2 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_d2), contextlib.redirect_stderr(err_d2):
            code_d2 = main(["run", "--resume", sdir_dirty, "--max-tokens", "100000", "--json"])
        self.assertEqual(code_d2, 2)
        self.assertIn("dirty", err_d2.getvalue().lower())

    def test_h1_h2_h3_h4_and_ux_polish(self) -> None:
        # H1: _norm_posix preserves dot-paths and strips ./ cleanly
        self.assertEqual(_norm_posix("./src/app.py"), "src/app.py")
        self.assertEqual(_norm_posix(".github/workflows/ci.yml."), ".github/workflows/ci.yml")
        self.assertEqual(_norm_posix("`./src/svc.py`,"), "src/svc.py")

        # H2: nested spec/ and testing/ inside src/ or pkg/ remain "prod"; root ones stay "test"
        self.assertEqual(classify_file("src/spec/parser.py"), "prod")
        self.assertEqual(classify_file("pkg/testing/api.py"), "prod")
        self.assertEqual(classify_file("spec/fixtures/example.md"), "test")
        self.assertEqual(classify_file("testing/sample.md"), "test")
        self.assertEqual(classify_file("tests/test_a.py"), "test")
        self.assertEqual(classify_file("pkg/testdata/golden.txt"), "test")
        self.assertEqual(classify_file("docs/spec/protocol.md"), "doc")
        self.assertEqual(classify_file("docs/testing/guide.md"), "doc")

        # H3: verified resume under --allow-same-model + omitted --coder-model on dual lane succeeds
        coder, _ = self._make_coder("h3-cod", tokens_in=200)
        rev, _ = self._make_reviewer("h3-rev", triage_tokens=100, review_tokens=100, angle_b_tokens=100)
        sdir_h3 = os.path.join(self.repo.external_dir, "s-h3")
        code1, out1, err1 = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--review-lane", "dual", "--allow-same-model",
            "--max-tokens", "600",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder),
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_h3, "--json",
        )
        self.assertEqual(code1, 1, out1 + err1)
        st1 = json.loads(out1)["state"]
        self.assertEqual(st1["last_completed_phase"], "verified")
        out2, err2 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
            code2 = main(["run", "--resume", sdir_h3, "--max-tokens", "100000", "--json"])
        self.assertEqual(code2, 0, out2.getvalue() + err2.getvalue())
        self.assertEqual(json.loads(out2.getvalue())["state"]["phase"], "completed")

        # Tampered author_model on Angle B receipt still rejected even with allow_same_model
        ab_path = st1["review_angle_b_receipt_path"]
        with open(ab_path, encoding="utf-8") as fh:
            ab_data = json.load(fh)
        ab_data["author_model"] = "gpt-5"
        with open(ab_path, "w", encoding="utf-8") as fh:
            json.dump(ab_data, fh)
        tampered = verify_angle_b_receipt(
            ab_path,
            live_head=ab_data["head_sha"],
            author_model="unspecified",
            effective_tier="L2",
            allow_same_model=True,
        )
        self.assertFalse(tampered.passed)
        self.assertTrue(any("ANGLE_B_AUTHOR_MODEL_MISMATCH" in e for e in tampered.errors))

        # H4: custom child inherits parent cmd when both are custom; fails when parent is NOT custom
        code_h4_ok, out_h4_ok, err_h4_ok = self._run_cli(
            "--brief", self.brief_path, "--dry-run", "--review-lane", "dual",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--coder-retry-agent", "custom", "--coder-retry-model", "gpt-5.4",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev), "--reviewer-model", "gemini-2.5-pro",
            "--angle-b-agent", "custom",
            "--state-dir", os.path.join(self.repo.external_dir, "s-h4-ok"), "--json",
        )
        self.assertEqual(code_h4_ok, 0, out_h4_ok + err_h4_ok)
        code_h4_err, _, err_h4_err = self._run_cli(
            "--brief", self.brief_path, "--dry-run", "--review-lane", "dual",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "gemini", "--reviewer-model", "gemini-2.5-pro",
            "--angle-b-agent", "custom",
            "--state-dir", os.path.join(self.repo.external_dir, "s-h4-err"), "--json",
        )
        self.assertEqual(code_h4_err, 2)
        self.assertIn("--angle-b-agent custom requires a non-empty --angle-b-cmd", err_h4_err)

        # Val-B UX 1: BOAT_CLAUDE_USAGE_JSON preferred over BOAT_CLAUDE_USAGE_SUMMARY (preserves 6-decimal USD)
        stderr_both = (
            "BOAT_CLAUDE_USAGE_SUMMARY: 总计 8,618 tokens（输入 2 / 输出 1,500 / 缓存写 5,040 / 缓存读 2,076，约 $0.0707）\n"
            'BOAT_CLAUDE_USAGE_JSON: {"input_tokens": 2, "output_tokens": 1500, "cache_creation_input_tokens": 5040, "cache_read_input_tokens": 2076, "total_tokens": 8618, "cost_usd": 0.070743}\n'
        )
        u_both = parse_usage_from_output("{}", stderr_both, prompt_chars=400, stage="review", round_num=1, model="claude-opus-5-6", duration_s=1.2)
        self.assertFalse(u_both.estimated)
        self.assertEqual(u_both.source, "boat_json")
        self.assertAlmostEqual(u_both.cost_usd or 0.0, 0.070743, places=6)

        u_json_only = parse_usage_from_output("{}", stderr_both.splitlines()[1], prompt_chars=400, stage="review", round_num=1, model="claude-opus-5-6", duration_s=1.2)
        self.assertEqual(u_json_only.source, "boat_json")
        self.assertAlmostEqual(u_json_only.cost_usd or 0.0, 0.070743, places=6)

        u_sum_only = parse_usage_from_output("{}", stderr_both.splitlines()[0], prompt_chars=400, stage="review", round_num=1, model="claude-opus-5-6", duration_s=1.2)
        self.assertEqual(u_sum_only.source, "boat_summary")
        self.assertAlmostEqual(u_sum_only.cost_usd or 0.0, 0.0707, places=4)

        # Val-B UX 2: Hydrator filters Python builtins and <=3-char generic identifiers
        self.repo.write("src/parser.py", "def parse_rate_limit_header(raw: str):\n    return int(raw)\n")
        self.repo.write("src/unrelated_now.py", "def get_now(key, val, res, err):\n    return int(len(str(dict(list()))))\n")
        self.repo.commit("chore: add parser and unrelated module")
        ux2_res = hydrate_context(
            self.repo.root,
            TaskBrief(
                source="brief",
                trust="trusted",
                title="Crash in parse_rate_limit_header",
                body="Calling `now` with int() str() len() dict() list() type() open() key val res err fails in parse_rate_limit_header.",
            ),
        )
        self.assertEqual(ux2_res.files_included, ["src/parser.py"])
        self.assertNotIn("now", ux2_res.symbols_matched)
        self.assertNotIn("int", ux2_res.symbols_matched)

        # Val-B UX 3: Word-boundary commit subject truncation
        subj = _sanitize_commit_subject("handle session token expiry check with constant-time substring comparison")
        self.assertLessEqual(len(subj), 72)
        self.assertNotIn("substri", subj.replace("substring", ""))
        self.assertTrue(subj.endswith("substring"))

    def test_r2_1_cost_telemetry_stop_resumes_cleanly_with_switch_or_flag(self) -> None:
        coder, _ = self._make_coder("r21-cod")
        rev_nocost, _ = self._make_reviewer("r21-rev-nocost", omit_cost=True)

        # Reject combining --max-cost-usd and --no-max-cost-usd
        code_bad, _, err_bad = self._run_cli(
            "--brief", self.brief_path, "--dry-run", "--max-cost-usd", "1.0", "--no-max-cost-usd",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_nocost), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", os.path.join(self.repo.external_dir, "s-r21-bad"), "--json",
        )
        self.assertEqual(code_bad, 2)
        self.assertIn("Cannot combine --no-max-cost-usd and --max-cost-usd", err_bad)

        # 1. Pause on cost telemetry unavailable -> --resume --max-tokens <N> auto-clears max_cost_usd & completes!
        sdir_sw = os.path.join(self.repo.external_dir, "s-r21-switch")
        code1, out1, err1 = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--max-cost-usd", "5.0",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_nocost), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_sw, "--json",
        )
        self.assertEqual(code1, 1, out1 + err1)
        st1 = json.loads(out1)["state"]
        self.assertIn("cost telemetry unavailable", st1["stop_reason"])
        self.assertIn("--no-max-cost-usd", st1["stop_reason"])
        out2, err2 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
            code2 = main(["run", "--resume", sdir_sw, "--max-tokens", "100000", "--json"])
        self.assertEqual(code2, 0, out2.getvalue() + err2.getvalue())
        st2 = json.loads(out2.getvalue())["state"]
        self.assertEqual(st2["phase"], "completed")
        self.assertIsNone(st2["run_options"]["max_cost_usd"])
        self.assertEqual(st2["run_options"]["max_tokens"], 100000)

        # 2. Pause on cost telemetry unavailable -> --resume --no-max-cost-usd clears max_cost_usd & completes!
        sdir_flag = os.path.join(self.repo.external_dir, "s-r21-flag")
        code3, out3, err3 = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--max-cost-usd", "5.0",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_nocost), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_flag, "--json",
        )
        self.assertEqual(code3, 1, out3 + err3)
        out4, err4 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out4), contextlib.redirect_stderr(err4):
            code4 = main(["run", "--resume", sdir_flag, "--no-max-cost-usd", "--json"])
        self.assertEqual(code4, 0, out4.getvalue() + err4.getvalue())
        st4 = json.loads(out4.getvalue())["state"]
        self.assertEqual(st4["phase"], "completed")
        self.assertIsNone(st4["run_options"]["max_cost_usd"])

    def _commit_base_config(self, text: str) -> None:
        self.repo.write(".no-slop-pr.yml", text)
        self.repo.commit("chore: update no-slop-pr config")

    def _read_state_json(self, sdir: str) -> dict[str, object]:
        with open(os.path.join(sdir, "state.json"), encoding="utf-8") as fh:
            return json.load(fh)

    def _start_cost_telemetry_stop(self, name: str, *, triage_tokens: int = 150) -> str:
        coder, _ = self._make_coder(f"{name}-cod")
        rev_nocost, _ = self._make_reviewer(f"{name}-rev", triage_tokens=triage_tokens, omit_cost=True)
        sdir = os.path.join(self.repo.external_dir, f"s-{name}")
        code, out, err = self._run_cli(
            "--brief", self.brief_path, "--skip-repro",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_nocost), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code, 1, out + err)
        state = self._read_state_json(sdir)
        self.assertEqual(state["run_options"]["max_cost_usd"], 5.0)
        self.assertIn("cost telemetry unavailable", (state.get("stop_reason") or "").lower())
        return sdir

    def _resume_expect_stopped(self, sdir: str, *flags: str) -> tuple[dict[str, object], str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["run", "--resume", sdir, *flags, "--json"])
        combined = out.getvalue() + err.getvalue()
        self.assertEqual(code, 1, combined)
        state = self._read_state_json(sdir)
        return state, (state.get("stop_reason") or "").lower(), combined

    def test_val_003_cleared_cost_cap_survives_bare_resumes(self) -> None:
        self._commit_base_config("run:\n  max_cost_usd: 5.0\n")
        sdir = self._start_cost_telemetry_stop("val003", triage_tokens=150)

        # Resume 1 clears max_cost_usd and triggers a resumable BUDGET_EXCEEDED stop (triage=150 > 100)
        for flags in (("--no-max-cost-usd", "--max-tokens", "100"), (), ()):
            with self.subTest(flags=flags):
                state, reason, output = self._resume_expect_stopped(sdir, *flags)
                self.assertIsNone(state["run_options"]["max_cost_usd"], output)
                self.assertNotIn("cost telemetry unavailable", reason)
                self.assertIn("budget_exceeded", reason)

    def test_val_004_cost_cap_replaced_by_token_cap_survives_bare_resumes(self) -> None:
        self._commit_base_config("run:\n  max_cost_usd: 5.0\n")
        sdir = self._start_cost_telemetry_stop("val004", triage_tokens=1200)

        # Resume 1 auto-clears max_cost_usd via --max-tokens 1000 and stops on BUDGET_EXCEEDED (1200 > 1000)
        for flags in (("--max-tokens", "1000"), (), ()):
            with self.subTest(flags=flags):
                state, reason, output = self._resume_expect_stopped(sdir, *flags)
                self.assertIsNone(state["run_options"]["max_cost_usd"], output)
                self.assertEqual(state["run_options"]["max_tokens"], 1000, output)
                self.assertNotIn("cost telemetry unavailable", reason)
                self.assertIn("budget_exceeded", reason)

    def test_val_005_config_cost_cap_remains_on_bare_resume(self) -> None:
        self._commit_base_config("run:\n  max_cost_usd: 5.0\n")
        sdir = self._start_cost_telemetry_stop("val005", triage_tokens=150)

        state, reason, output = self._resume_expect_stopped(sdir)
        self.assertEqual(state["run_options"]["max_cost_usd"], 5.0, output)
        self.assertIn("cost telemetry unavailable", reason)

    def test_val_006_saved_null_token_cap_differs_from_absent_key(self) -> None:
        self._commit_base_config("run:\n  max_cost_usd: 5.0\n")
        sdir = self._start_cost_telemetry_stop("val006", triage_tokens=150)
        options = self._read_state_json(sdir)["run_options"]
        self.assertIn("max_tokens", options)
        self.assertIsNone(options["max_tokens"])

        self._commit_base_config("run:\n  max_cost_usd: 5.0\n  max_tokens: 50000\n")
        state, reason, output = self._resume_expect_stopped(sdir)
        self.assertIsNone(state["run_options"]["max_tokens"], output)
        self.assertIn("cost telemetry unavailable", reason)

        del state["run_options"]["max_tokens"]
        with open(os.path.join(sdir, "state.json"), "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        state, reason, output = self._resume_expect_stopped(sdir)
        self.assertEqual(state["run_options"]["max_tokens"], 50000, output)
        self.assertIn("cost telemetry unavailable", reason)

    def test_r2_3_and_r2_4_pending_and_verified_resume_bind_test_cmd_and_ignore_cache_only_untracked(self) -> None:
        coder, cod_log = self._make_coder("r23-cod", tokens_in=300)
        rev, rev_log = self._make_reviewer("r23-rev", triage_tokens=150, review_tokens=200, angle_b_tokens=150)

        # Test command creates .pytest_cache/v/cache/nodeids (repo has no .gitignore) and exits 0
        cache_test_cmd = (
            "python3 -c \"import os; os.makedirs('.pytest_cache/v/cache', exist_ok=True); "
            "open('.pytest_cache/v/cache/nodeids', 'w').write('[]')\""
        )

        # 1. pending_round (fix_committed): reject --test-cmd false, reject stray untracked file, accept .pytest_cache!
        sdir_pr = os.path.join(self.repo.external_dir, "s-r23-pending")
        code1, out1, err1 = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--test-cmd", cache_test_cmd,
            "--max-tokens", "550",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_pr, "--json",
        )
        self.assertEqual(code1, 1, out1 + err1)
        st1 = json.loads(out1)["state"]
        self.assertEqual(st1["pending_round"]["substage"], "fix_committed")
        self.assertEqual(st1["pending_round"]["test_cmd"], cache_test_cmd)
        self.assertIsNone(st1["pending_round"]["repro_command"])

        # Overriding --test-cmd false must fail closed (exit 2), NEVER certify false -> exit 0!
        out_bad_t, err_bad_t = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_bad_t), contextlib.redirect_stderr(err_bad_t):
            code_bad_t = main(["run", "--resume", sdir_pr, "--max-tokens", "100000", "--test-cmd", "false", "--json"])
        self.assertEqual(code_bad_t, 2)
        self.assertIn("--test-cmd mismatch", err_bad_t.getvalue())

        # Adding a non-cache untracked file must STILL fail closed (exit 2)
        stray = os.path.join(st1["worktree_path"], "stray.txt")
        with open(stray, "w", encoding="utf-8") as fh:
            fh.write("untracked\n")
        out_stray, err_stray = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_stray), contextlib.redirect_stderr(err_stray):
            code_stray = main(["run", "--resume", sdir_pr, "--max-tokens", "100000", "--json"])
        self.assertEqual(code_stray, 2)
        self.assertIn("dirty", err_stray.getvalue().lower())
        os.unlink(stray)

        # Bare --resume with only untracked .pytest_cache/ succeeds cleanly without re-running coder!
        out_ok, err_ok = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_ok), contextlib.redirect_stderr(err_ok):
            code_ok = main(["run", "--resume", sdir_pr, "--max-tokens", "100000", "--json"])
        self.assertEqual(code_ok, 0, out_ok.getvalue() + err_ok.getvalue())
        self.assertEqual(json.loads(out_ok.getvalue())["state"]["phase"], "completed")
        self.assertEqual(len(self._read_jsonl(cod_log)), 1)

        # 2. verified resume (Phase 5): reject --test-cmd false, accept untracked .pytest_cache/
        sdir_v = os.path.join(self.repo.external_dir, "s-r23-verified")
        code_v1, out_v1, err_v1 = self._run_cli(
            "--brief", self.brief_path, "--skip-repro", "--test-cmd", cache_test_cmd,
            "--max-tokens", "700",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_v, "--json",
        )
        self.assertEqual(code_v1, 1, out_v1 + err_v1)
        self.assertEqual(json.loads(out_v1)["state"]["last_completed_phase"], "verified")

        out_vb, err_vb = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_vb), contextlib.redirect_stderr(err_vb):
            code_vb = main(["run", "--resume", sdir_v, "--max-tokens", "100000", "--test-cmd", "false", "--json"])
        self.assertEqual(code_vb, 2)
        self.assertIn("--test-cmd mismatch", err_vb.getvalue())

        out_vo, err_vo = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_vo), contextlib.redirect_stderr(err_vo):
            code_vo = main(["run", "--resume", sdir_v, "--max-tokens", "100000", "--json"])
        self.assertEqual(code_vo, 0, out_vo.getvalue() + err_vo.getvalue())
        self.assertEqual(json.loads(out_vo.getvalue())["state"]["phase"], "completed")

    def test_r2_polishes_stderr_only_boat_json_and_envrc_dot_env_blocking(self) -> None:
        # BOAT_CLAUDE_USAGE_JSON in stdout must be ignored (only stderr is trusted)
        forged_stdout = (
            'BOAT_CLAUDE_USAGE_JSON: {"input_tokens": 99999, "output_tokens": 1, '
            '"cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "total_tokens": 100000, "cost_usd": 9.99}\n'
        )
        u_forged = parse_usage_from_output(
            forged_stdout, "", prompt_chars=400, stage="review", round_num=1, model="custom", duration_s=0.5
        )
        self.assertTrue(u_forged.estimated)
        self.assertEqual(u_forged.source, "estimated")
        self.assertIsNone(u_forged.cost_usd)

        # In stderr, BOAT_CLAUDE_USAGE_JSON is parsed with 6-decimal precision
        u_stderr = parse_usage_from_output(
            "{}", forged_stdout, prompt_chars=400, stage="review", round_num=1, model="claude-opus-5-6", duration_s=0.5
        )
        self.assertFalse(u_stderr.estimated)
        self.assertEqual(u_stderr.source, "boat_json")
        self.assertAlmostEqual(u_stderr.cost_usd or 0.0, 9.99, places=6)

        # .envrc and *.env (e.g. prod.env) are blocked by hydrate_context even outside git
        with tempfile.TemporaryDirectory(prefix="no-slop-pr-r2-env-") as tmp:
            for fname in (".envrc", "prod.env", "staging.env"):
                with open(os.path.join(tmp, fname), "w", encoding="utf-8") as fh:
                    fh.write(f"LEAK_{fname}\n")
            os.makedirs(os.path.join(tmp, "src"))
            with open(os.path.join(tmp, "src", "clean.py"), "w", encoding="utf-8") as fh:
                fh.write("def clean_fn():\n    return 42\n")
            res = hydrate_context(
                tmp,
                TaskBrief(source="brief", trust="untrusted", title="Probe env files", body=".envrc prod.env staging.env src/clean.py"),
            )
            self.assertEqual(res.files_included, ["src/clean.py"])
            self.assertNotIn("LEAK_", res.context_block)


if __name__ == "__main__":
    unittest.main()
