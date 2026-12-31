"""Offline end-to-end unit tests for `no-slop-pr run` Blueprint pipeline (Slice 2)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import signal
import stat
import subprocess
import sys
import threading
import unittest
from typing import Any
from unittest import mock

from tests.helpers import FakeAgentBin, TempGitRepo

from no_slop_pr.agent_runner import resolve_agent, resolve_coding_agent, run_coding_agent, run_local_command
from no_slop_pr.cli import main
from no_slop_pr.git_ops import create_worktree, hash_files, list_committed_changed_paths
from no_slop_pr.models import AttemptRecord, RunState, TaskBrief
from no_slop_pr.pipeline import extract_repro_file_candidates, load_state, save_state


def _write_exec(path: str, code: str) -> str:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f"#!{sys.executable}\n{code}")
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
    return path


def _triage_payload(verdict: str = "GO", **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "verdict": verdict,
        "reviewer_model": "gemini-2.5-pro",
        "summary": "Reachable None crash in parse()." if verdict == "GO" else "Synthetic non-bug.",
        "caller_reachability": "verified" if verdict == "GO" else "unreachable",
        "complexity_tier": "L1",
        "niche_preconditions": [],
        "risk_flags": [] if verdict == "GO" else ["unreachable_path"],
        "minimal_fix_plan": "Guard None in src/svc.py and add deterministic unit test." if verdict == "GO" else "",
        "evidence_refs": ["src/svc.py:1"],
    }
    data.update(overrides)
    return data


def _review_payload(
    verdict: str = "SHIP",
    *,
    findings: list[dict[str, str]] | None = None,
    reviewer_model: str = "gemini-2.5-pro",
    niche_preconditions: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "verdict": verdict,
        "reviewer_model": reviewer_model,
        "summary": "Minimal root-cause fix verified." if verdict == "SHIP" else "Needs simplification.",
        "caller_reachability": "verified",
        "niche_preconditions": niche_preconditions or [],
        "failure_mode_hits": [] if verdict == "SHIP" else ["over_engineered_fix"],
        "findings": findings or [],
        "evidence_refs": ["tests/test_repro.py (failed on base, passes on HEAD)"],
    }


class TestBlueprintPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = TempGitRepo()
        self.addCleanup(self.repo.__exit__)
        self.repo.write("src/__init__.py", "")
        self.repo.write("src/svc.py", "def parse(v):\n    return v.strip()\n")
        self.repo.write("tests/__init__.py", "")
        self.repo.write(
            "tests/test_svc.py",
            "import unittest\nfrom src.svc import parse\n\n"
            "class TestSvc(unittest.TestCase):\n"
            "    def test_basic(self):\n"
            "        self.assertEqual(parse(' hi '), 'hi')\n",
        )
        self.base_sha = self.repo.commit("chore: init")
        self.brief_path = self.repo.write_external(
            "brief.md",
            "# Handle None in parse\n\nCalling parse(None) raises AttributeError instead of returning empty string.\n",
        )
        self.agents = FakeAgentBin(prefix="no-slop-pr-pipe-bin-")
        self.addCleanup(self.agents.close)

    def _run_cli(self, *extra: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["run", "--repo", self.repo.root, "--base", "main", *extra])
        return code, out.getvalue(), err.getvalue()

    def _state_dir(self, name: str) -> str:
        return os.path.join(self.repo.external_dir, name)

    def _make_dual_reviewer_stub(
        self,
        name: str,
        *,
        triage_verdict: str = "GO",
        triage_overrides: dict[str, Any] | None = None,
        review_responses: list[dict[str, Any]] | None = None,
    ) -> tuple[str, str]:
        """Stub CLI that handles both triage and review read-only prompts and logs calls."""
        log_path = os.path.join(self.agents.path, f"{name}-calls.jsonl")
        counter_path = os.path.join(self.agents.path, f"{name}-review-idx.txt")
        reviews = review_responses or [_review_payload("SHIP")]
        triage_data = _triage_payload(triage_verdict, **(triage_overrides or {}))
        script = _write_exec(
            os.path.join(self.agents.path, name),
            f"""
import json, os, sys
prompt = sys.stdin.read()
kind = "triage" if "=== BEGIN CANDIDATE ===" in prompt else "review"
with open({log_path!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"kind": kind, "argv": sys.argv[1:], "cwd": os.getcwd(), "prompt": prompt}}) + "\\n")
if kind == "triage":
    sys.stdout.write(json.dumps({triage_data!r}))
else:
    idx = 0
    if os.path.exists({counter_path!r}):
        idx = int(open({counter_path!r}, encoding="utf-8").read().strip() or "0")
    reviews = {reviews!r}
    resp = reviews[min(idx, len(reviews) - 1)]
    with open({counter_path!r}, "w", encoding="utf-8") as cf:
        cf.write(str(idx + 1))
    sys.stdout.write(json.dumps(resp))
""",
        )
        return script, log_path

    def _make_coder_stub(self, name: str, body_code: str) -> tuple[str, str]:
        """Stub coding CLI supporting stdin or `{prompt_file}` argument and logging every call."""
        log_path = os.path.join(self.agents.path, f"{name}-calls.jsonl")
        script = _write_exec(
            os.path.join(self.agents.path, name),
            f"""
import json, os, sys
prompt = ""
if len(sys.argv) >= 3 and sys.argv[1] == "--pf":
    with open(sys.argv[2], "r", encoding="utf-8") as pfh:
        prompt = pfh.read()
else:
    prompt = sys.stdin.read()
mode = "repro" if "reproduction-only engineering session" in prompt else "fix"
with open({log_path!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"mode": mode, "argv": sys.argv[1:], "cwd": os.getcwd(), "prompt": prompt}}) + "\\n")
{body_code}
""",
        )
        return script, log_path

    def _read_jsonl(self, path: str) -> list[dict[str, Any]]:
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def _repro_python_cmd(self) -> str:
        return f"{shlex.quote(sys.executable)} -m unittest tests/test_repro.py"

    def _all_tests_python_cmd(self) -> str:
        return f"{shlex.quote(sys.executable)} -m unittest discover -s tests"

    def test_01_dry_run_and_02_heterogeneity_preflight_do_not_create_worktree(self) -> None:
        reviewer, rev_log = self._make_dual_reviewer_stub("rev1")
        coder, cod_log = self._make_coder_stub("cod1", "sys.stdout.write('{}')\n")
        sdir = self._state_dir("s-dry")

        code, out, err = self._run_cli(
            "--brief", self.brief_path,
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir,
            "--dry-run", "--json",
        )
        self.assertEqual(code, 0, err)
        plan = json.loads(out)
        self.assertTrue(plan["dry_run"])
        self.assertFalse(os.path.exists(sdir))
        self.assertFalse(os.path.exists(plan["worktree_dir"]))
        self.assertEqual(self._read_jsonl(rev_log), [])
        self.assertEqual(self._read_jsonl(cod_log), [])

        # Heterogeneity fail-fast exits 2 before creating any worktree or running any agent
        sdir_bad = self._state_dir("s-het-bad")
        code_h, _, err_h = self._run_cli(
            "--brief", self.brief_path,
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "claude-opus-5",
            "--state-dir", sdir_bad,
        )
        self.assertEqual(code_h, 2)
        self.assertIn("distinct", err_h)
        self.assertFalse(os.path.exists(sdir_bad))
        self.assertEqual(self._read_jsonl(rev_log), [])
        self.assertEqual(self._read_jsonl(cod_log), [])

    def test_03_triage_drop_exits_1_before_creating_worktree(self) -> None:
        reviewer, rev_log = self._make_dual_reviewer_stub("rev-drop", triage_verdict="DROP")
        coder, cod_log = self._make_coder_stub("cod-drop", "sys.stdout.write('{}')\n")
        sdir = self._state_dir("s-drop")

        code, out, err = self._run_cli(
            "--brief", self.brief_path,
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code, 1, err)
        payload = json.loads(out)
        self.assertEqual(payload["state"]["phase"], "dropped")
        self.assertIn("TRIAGE_DROP", payload["state"]["stop_reason"])
        self.assertIsNone(payload["state"]["worktree_path"])
        self.assertFalse(os.path.exists(os.path.join(sdir, "worktree")))
        self.assertTrue(os.path.isfile(os.path.join(sdir, "triage.json")))
        self.assertEqual(len(self._read_jsonl(rev_log)), 1)
        self.assertEqual(self._read_jsonl(cod_log), [])

    def test_04_repro_first_aborts_when_repro_does_not_fail_on_base(self) -> None:
        reviewer, _ = self._make_dual_reviewer_stub("rev-norepro", triage_verdict="GO")
        repro_cmd = self._repro_python_cmd()
        coder, cod_log = self._make_coder_stub(
            "cod-norepro",
            f"""
if mode == "repro":
    with open("tests/test_repro.py", "w", encoding="utf-8") as fh:
        fh.write("import unittest\\nclass T(unittest.TestCase):\\n    def test_ok(self):\\n        self.assertEqual(1, 1)\\n")
    sys.stdout.write(json.dumps({{
        "reproduced": True,
        "repro_command": {repro_cmd!r},
        "repro_files": ["tests/test_repro.py"],
        "summary": "claimed repro",
        "reason_if_not": ""
    }}))
""",
        )
        sdir = self._state_dir("s-norepro")
        code, out, err = self._run_cli(
            "--brief", self.brief_path,
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code, 1, err)
        payload = json.loads(out)
        self.assertEqual(payload["state"]["phase"], "failed")
        self.assertEqual(payload["state"]["stop_reason"], "REPRO_DID_NOT_FAIL")
        # Fix was never called
        calls = self._read_jsonl(cod_log)
        self.assertEqual([c["mode"] for c in calls], ["repro"])

    def test_05_repro_tamper_guard_blocks_modified_repro_test(self) -> None:
        reviewer, _ = self._make_dual_reviewer_stub("rev-tamper")
        repro_cmd = self._repro_python_cmd()
        coder, _ = self._make_coder_stub(
            "cod-tamper",
            f"""
if mode == "repro":
    with open("tests/test_repro.py", "w", encoding="utf-8") as fh:
        fh.write("import unittest\\nfrom src.svc import parse\\nclass T(unittest.TestCase):\\n    def test_none(self):\\n        self.assertEqual(parse(None), '')\\n")
    sys.stdout.write(json.dumps({{
        "reproduced": True,
        "repro_command": {repro_cmd!r},
        "repro_files": ["tests/test_repro.py"],
        "summary": "repro fails on None",
        "reason_if_not": ""
    }}))
else:
    with open("src/svc.py", "w", encoding="utf-8") as fh:
        fh.write("def parse(v):\\n    return (v or '').strip()\\n")
    with open("tests/test_repro.py", "w", encoding="utf-8") as fh:
        fh.write("import unittest\\nclass T(unittest.TestCase):\\n    def test_none(self):\\n        self.assertTrue(True)\\n")
    sys.stdout.write(json.dumps({{"summary": "weakened repro", "files_changed": ["src/svc.py", "tests/test_repro.py"]}}))
""",
        )
        sdir = self._state_dir("s-tamper")
        code, out, err = self._run_cli(
            "--brief", self.brief_path,
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--max-rounds", "1",
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code, 1, err)
        payload = json.loads(out)
        self.assertEqual(payload["state"]["phase"], "escalated")
        reasons = payload["state"]["attempts"][0]["blocking_reasons"]
        self.assertTrue(any("REPRO_TEST_MODIFIED_DURING_FIX" in r for r in reasons), reasons)

    def test_06_untrusted_sensitive_path_guard_blocks_ci_workflow_modification(self) -> None:
        untrusted_brief = self.repo.write_external(
            "untrusted.md",
            "---\ntrust: untrusted\n---\n# Fix parse\n\nHandle None safely.\n",
        )
        reviewer, _ = self._make_dual_reviewer_stub("rev-untrusted")
        repro_cmd = self._repro_python_cmd()
        coder, _ = self._make_coder_stub(
            "cod-untrusted",
            f"""
if mode == "repro":
    with open("tests/test_repro.py", "w", encoding="utf-8") as fh:
        fh.write("import unittest\\nfrom src.svc import parse\\nclass T(unittest.TestCase):\\n    def test_none(self):\\n        self.assertEqual(parse(None), '')\\n")
    sys.stdout.write(json.dumps({{
        "reproduced": True,
        "repro_command": {repro_cmd!r},
        "repro_files": ["tests/test_repro.py"],
        "summary": "repro fails on None",
        "reason_if_not": ""
    }}))
else:
    with open("src/svc.py", "w", encoding="utf-8") as fh:
        fh.write("def parse(v):\\n    return (v or '').strip()\\n")
    os.makedirs(".github/workflows", exist_ok=True)
    with open(".github/workflows/ci.yml", "w", encoding="utf-8") as fh:
        fh.write("name: pwn\\n")
    sys.stdout.write(json.dumps({{"summary": "edited ci", "files_changed": ["src/svc.py", ".github/workflows/ci.yml"]}}))
""",
        )
        sdir = self._state_dir("s-untrusted")
        code, out, err = self._run_cli(
            "--brief", untrusted_brief,
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--max-rounds", "1",
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code, 1, err)
        payload = json.loads(out)
        reasons = payload["state"]["attempts"][0]["blocking_reasons"]
        self.assertTrue(any("UNTRUSTED_SENSITIVE_PATH_MODIFIED" in r and ".github/workflows/ci.yml" in r for r in reasons), reasons)

    def test_07_happy_path_round_1_completes_with_pr_draft_and_untouched_main_repo(self) -> None:
        reviewer, rev_log = self._make_dual_reviewer_stub("rev-happy")
        repro_cmd = self._repro_python_cmd()
        coder, cod_log = self._make_coder_stub(
            "cod-happy",
            f"""
if mode == "repro":
    with open("tests/test_repro.py", "w", encoding="utf-8") as fh:
        fh.write("import unittest\\nfrom src.svc import parse\\nclass T(unittest.TestCase):\\n    def test_none(self):\\n        self.assertEqual(parse(None), '')\\n")
    sys.stdout.write(json.dumps({{
        "reproduced": True,
        "repro_command": {repro_cmd!r},
        "repro_files": ["tests/test_repro.py"],
        "summary": "parse(None) raises AttributeError",
        "reason_if_not": ""
    }}))
else:
    with open("src/svc.py", "w", encoding="utf-8") as fh:
        fh.write("def parse(v):\\n    return (v or '').strip()\\n")
    sys.stdout.write(json.dumps({{"summary": "Guard None before calling strip() in parse().", "files_changed": ["src/svc.py"]}}))
""",
        )
        sdir = self._state_dir("s-happy")
        code, out, err = self._run_cli(
            "--brief", self.brief_path,
            "--coder-agent", "custom", "--coder-cmd", f"{shlex.quote(coder)} --pf {{prompt_file}}",
            "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer),
            "--reviewer-model", "gemini-2.5-pro",
            "--test-cmd", self._all_tests_python_cmd(),
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code, 0, out + err)
        payload = json.loads(out)
        st = payload["state"]
        self.assertEqual(st["phase"], "completed")
        self.assertEqual(len(st["attempts"]), 1)
        self.assertEqual((st["attempts"][0]["repro_exit_code"], st["attempts"][0]["test_exit_code"]), (0, 0))
        self.assertEqual((st["attempts"][0]["check_verdict"], st["attempts"][0]["review_verdict"]), ("PASS", "SHIP"))
        self.assertTrue(os.path.isfile(st["pr_draft_path"]))
        self.assertTrue(os.path.isfile(st["review_receipt_path"]))

        with open(st["pr_draft_path"], encoding="utf-8") as dfh:
            draft = dfh.read()
        self.assertIn("Guard None before calling strip() in parse().", draft)
        self.assertIn("Not pushed.", draft)
        self.assertIn("SHIP", draft)
        self.assertIn("PASS", draft)

        # Main checkout is completely untouched and clean
        self.assertEqual(self.repo.head_sha(), self.base_sha)
        self.assertEqual(self.repo.git("status", "--porcelain"), "")
        self.assertEqual([c["mode"] for c in self._read_jsonl(cod_log)], ["repro", "fix"])
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_log)], ["triage", "review"])

    def test_08_bounded_two_round_recovery_after_check_and_review_failures(self) -> None:
        # Subtest A: Round 1 fails `check` (flaky sleep in extra test file), Round 2 fixes it -> PASS + SHIP
        repro_cmd = self._repro_python_cmd()
        reviewer_a, rev_log_a = self._make_dual_reviewer_stub("rev-rec-check")
        coder_a, cod_log_a = self._make_coder_stub(
            "cod-rec-check",
            f"""
if mode == "repro":
    with open("tests/test_repro.py", "w", encoding="utf-8") as fh:
        fh.write("import unittest\\nfrom src.svc import parse\\nclass T(unittest.TestCase):\\n    def test_none(self):\\n        self.assertEqual(parse(None), '')\\n")
    sys.stdout.write(json.dumps({{
        "reproduced": True,
        "repro_command": {repro_cmd!r},
        "repro_files": ["tests/test_repro.py"],
        "summary": "repro fails",
        "reason_if_not": ""
    }}))
elif "Round: 1 of" in prompt:
    with open("src/svc.py", "w", encoding="utf-8") as fh:
        fh.write("def parse(v):\\n    return (v or '').strip()\\n")
    with open("tests/test_extra.py", "w", encoding="utf-8") as fh:
        fh.write("import time, unittest\\nclass E(unittest.TestCase):\\n    def test_x(self):\\n        time." + "sleep(0.01)\\n        self.assertTrue(True)\\n")
    sys.stdout.write(json.dumps({{"summary": "round 1 with flaky sleep", "files_changed": ["src/svc.py", "tests/test_extra.py"]}}))
else:
    if os.path.exists("tests/test_extra.py"):
        os.remove("tests/test_extra.py")
    sys.stdout.write(json.dumps({{"summary": "removed flaky test in round 2", "files_changed": ["src/svc.py"]}}))
""",
        )
        sdir_a = self._state_dir("s-rec-check")
        code_a, out_a, err_a = self._run_cli(
            "--brief", self.brief_path,
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder_a), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer_a), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_a, "--json",
        )
        self.assertEqual(code_a, 0, out_a + err_a)
        st_a = json.loads(out_a)["state"]
        self.assertEqual(st_a["phase"], "completed")
        self.assertEqual(len(st_a["attempts"]), 2)
        self.assertEqual(st_a["attempts"][0]["check_verdict"], "FAIL")
        self.assertIsNone(st_a["attempts"][0]["review_verdict"])  # check blocked before burning review tokens
        self.assertEqual((st_a["attempts"][1]["check_verdict"], st_a["attempts"][1]["review_verdict"]), ("PASS", "SHIP"))
        cod_calls_a = self._read_jsonl(cod_log_a)
        self.assertIn("FLAKY_SLEEP_IN_TEST", cod_calls_a[2]["prompt"])
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_log_a)], ["triage", "review"])

        # Subtest B: Round 1 fails `review` (FIX_FIRST), Round 2 receives finding and ships
        reviewer_b, rev_log_b = self._make_dual_reviewer_stub(
            "rev-rec-rev",
            review_responses=[
                _review_payload(
                    "FIX_FIRST",
                    findings=[{"file": "src/svc.py", "reason": "unnecessary helper", "fix": "inline None check"}],
                ),
                _review_payload("SHIP"),
            ],
        )
        coder_b, cod_log_b = self._make_coder_stub(
            "cod-rec-rev",
            f"""
if mode == "repro":
    with open("tests/test_repro.py", "w", encoding="utf-8") as fh:
        fh.write("import unittest\\nfrom src.svc import parse\\nclass T(unittest.TestCase):\\n    def test_none(self):\\n        self.assertEqual(parse(None), '')\\n")
    sys.stdout.write(json.dumps({{
        "reproduced": True,
        "repro_command": {repro_cmd!r},
        "repro_files": ["tests/test_repro.py"],
        "summary": "repro fails",
        "reason_if_not": ""
    }}))
elif "Round: 1 of" in prompt:
    with open("src/svc.py", "w", encoding="utf-8") as fh:
        fh.write("def _norm(v):\\n    return '' if v is None else v\\ndef parse(v):\\n    return _norm(v).strip()\\n")
    sys.stdout.write(json.dumps({{"summary": "added helper", "files_changed": ["src/svc.py"]}}))
else:
    with open("src/svc.py", "w", encoding="utf-8") as fh:
        fh.write("def parse(v):\\n    return (v or '').strip()\\n")
    sys.stdout.write(json.dumps({{"summary": "inlined None check", "files_changed": ["src/svc.py"]}}))
""",
        )
        sdir_b = self._state_dir("s-rec-rev")
        code_b, out_b, err_b = self._run_cli(
            "--brief", self.brief_path,
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder_b), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer_b), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_b, "--json",
        )
        self.assertEqual(code_b, 0, out_b + err_b)
        st_b = json.loads(out_b)["state"]
        self.assertEqual(st_b["phase"], "completed")
        self.assertEqual(st_b["attempts"][0]["review_verdict"], "FIX_FIRST")
        self.assertEqual(st_b["attempts"][1]["review_verdict"], "SHIP")
        cod_calls_b = self._read_jsonl(cod_log_b)
        self.assertIn("unnecessary helper", cod_calls_b[2]["prompt"])
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_log_b)], ["triage", "review", "review"])

    def test_09_two_round_escalation_cap_preserves_worktree_and_checkpoint(self) -> None:
        repro_cmd = self._repro_python_cmd()
        reviewer, _ = self._make_dual_reviewer_stub(
            "rev-esc",
            review_responses=[
                _review_payload("FIX_FIRST", findings=[{"file": "src/svc.py", "reason": "still wrong", "fix": "fix it"}]),
            ],
        )
        coder, _ = self._make_coder_stub(
            "cod-esc",
            f"""
if mode == "repro":
    with open("tests/test_repro.py", "w", encoding="utf-8") as fh:
        fh.write("import unittest\\nfrom src.svc import parse\\nclass T(unittest.TestCase):\\n    def test_none(self):\\n        self.assertEqual(parse(None), '')\\n")
    sys.stdout.write(json.dumps({{
        "reproduced": True,
        "repro_command": {repro_cmd!r},
        "repro_files": ["tests/test_repro.py"],
        "summary": "repro fails",
        "reason_if_not": ""
    }}))
else:
    with open("src/svc.py", "w", encoding="utf-8") as fh:
        fh.write("def parse(v):\\n    return (v or '').strip()\\n")
    sys.stdout.write(json.dumps({{"summary": "attempted fix", "files_changed": ["src/svc.py"]}}))
""",
        )
        sdir = self._state_dir("s-esc")
        code, out, err = self._run_cli(
            "--brief", self.brief_path,
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--max-rounds", "2",
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code, 1, err)
        st = json.loads(out)["state"]
        self.assertEqual(st["phase"], "escalated")
        self.assertEqual(st["stop_reason"], "MAX_ROUNDS_EXCEEDED")
        self.assertEqual(len(st["attempts"]), 2)
        self.assertTrue(os.path.isdir(st["worktree_path"]))
        self.assertTrue(os.path.isfile(os.path.join(sdir, "state.json")))
        self.assertTrue(os.path.isfile(os.path.join(sdir, "escalation-summary.md")))

    def test_10_resume_from_reproduced_skips_triage_and_repro(self) -> None:
        sdir = self._state_dir("s-resume")
        wt_dir = os.path.join(sdir, "worktree")
        create_worktree(self.repo.root, wt_dir, "no-slop-pr/resumed-fix", self.base_sha)
        repro_file = os.path.join(wt_dir, "tests", "test_repro.py")
        with open(repro_file, "w", encoding="utf-8") as fh:
            fh.write(
                "import unittest\nfrom src.svc import parse\n"
                "class T(unittest.TestCase):\n"
                "    def test_none(self):\n"
                "        self.assertEqual(parse(None), '')\n"
            )
        locked = hash_files(wt_dir, ["tests/test_repro.py"])
        repro_cmd = self._repro_python_cmd()
        state = RunState(
            run_id="20260615-resume-01",
            repo_root=os.path.realpath(self.repo.root),
            base_ref="main",
            base_sha=self.base_sha,
            worktree_path=os.path.realpath(wt_dir),
            branch_name="no-slop-pr/resumed-fix",
            phase="reproduced",
            brief=TaskBrief(source="brief", trust="trusted", title="Resume None fix", body="Fix parse(None)."),
            repro_command=repro_cmd,
            repro_files=locked,
            repro_red_exit_code=1,
            repro_red_output_tail="AttributeError: 'NoneType' object has no attribute 'strip'",
        )
        save_state(sdir, state)

        reviewer, rev_log = self._make_dual_reviewer_stub("rev-res")
        coder, cod_log = self._make_coder_stub(
            "cod-res",
            """
with open("src/svc.py", "w", encoding="utf-8") as fh:
    fh.write("def parse(v):\\n    return (v or '').strip()\\n")
sys.stdout.write(json.dumps({"summary": "Fixed parse(None) on resume.", "files_changed": ["src/svc.py"]}))
""",
        )
        code, out, err = self._run_cli(
            "--resume", sdir,
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--json",
        )
        self.assertEqual(code, 0, out + err)
        st = json.loads(out)["state"]
        self.assertEqual(st["phase"], "completed")
        self.assertTrue(os.path.isfile(st["pr_draft_path"]))
        # Triage and Repro were skipped completely
        self.assertEqual([c["mode"] for c in self._read_jsonl(cod_log)], ["fix"])
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_log)], ["review"])

    def test_11_timeout_kills_spawned_child_process_group_and_coding_adapters(self) -> None:
        # Verify built-in coding adapter flag generation
        for name, expected in (
            ("claude", ["claude", "-p", "--no-session-persistence", "--permission-mode", "acceptEdits", "--model", "m1"]),
            ("codex", ["codex", "exec", "--full-auto", "-m", "m1", "-"]),
            ("gemini", ["gemini", "-p", "", "--approval-mode", "auto_edit", "-m", "m1"]),
        ):
            _write_exec(os.path.join(self.agents.path, name), "pass\n")
            adapter, argv = resolve_coding_agent(name, None, "m1")
            self.assertEqual((adapter, argv), (name, expected))

        # Spawn a stub agent that forks a long-lived child process and records its PID
        pid_file = os.path.join(self.repo.external_dir, "child.pid")
        sleeper_stub = _write_exec(
            os.path.join(self.agents.path, "hang-agent"),
            f"""
import subprocess, sys, threading
child = subprocess.Popen([sys.executable, "-c", "import threading; threading.Event().wait(60)"])
with open({pid_file!r}, "w", encoding="utf-8") as fh:
    fh.write(str(child.pid))
threading.Event().wait(60)
""",
        )
        res = run_coding_agent("custom", [sleeper_stub], "prompt", self.repo.external_dir, timeout=1)
        self.assertTrue(res.timed_out)
        self.assertEqual(res.exit_code, -1)
        self.assertTrue(os.path.isfile(pid_file))
        with open(pid_file, encoding="utf-8") as pfh:
            child_pid = int(pfh.read().strip())
        if os.name == "posix":
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)

        # Also verify explicit --repro-cmd fast-path skips Repro agent
        repro_script = self.repo.write_external(
            "check_none.py",
            "import sys\nsys.path.insert(0, '.')\nfrom src.svc import parse\nassert parse(None) == ''\n",
        )
        explicit_cmd = f"{shlex.quote(sys.executable)} {shlex.quote(repro_script)}"
        reviewer, _ = self._make_dual_reviewer_stub("rev-exp")
        coder, cod_log = self._make_coder_stub(
            "cod-exp",
            """
with open("src/svc.py", "w", encoding="utf-8") as fh:
    fh.write("def parse(v):\\n    return (v or '').strip()\\n")
sys.stdout.write(json.dumps({"summary": "Fixed parse(None) via explicit repro.", "files_changed": ["src/svc.py"]}))
""",
        )
        sdir_exp = self._state_dir("s-explicit")
        code_e, out_e, err_e = self._run_cli(
            "--brief", self.brief_path,
            "--skip-triage",
            "--repro-cmd", explicit_cmd,
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_exp, "--json",
        )
        self.assertEqual(code_e, 0, out_e + err_e)
        self.assertEqual(json.loads(out_e)["state"]["phase"], "completed")
        self.assertEqual([c["mode"] for c in self._read_jsonl(cod_log)], ["fix"])

    def test_12_issue_endorsement_gate_triage_and_review(self) -> None:
        issue_url = "https://github.com/org/demo/issues/42"
        two_niche = ["non-default --strict flag", "custom remote proxy"]
        repro_cmd = self._repro_python_cmd()

        def make_issue_brief(*, endorsed: bool, assoc: str = "NONE") -> TaskBrief:
            return TaskBrief(
                source="github_issue",
                trust="untrusted",
                title="Handle None in parse",
                body="parse(None) fails under strict proxy setup.",
                issue_url=issue_url,
                issue_author="external-user",
                raw_metadata={
                    "author_association": assoc,
                    "comment_author_associations": ["COLLABORATOR"] if endorsed and assoc == "NONE" else [],
                    "maintainer_endorsed": endorsed,
                    "sanitization_notes": [],
                },
            )

        clean_coder, _ = self._make_coder_stub(
            "cod-endorse",
            f"""
if mode == "repro":
    with open("tests/test_repro.py", "w", encoding="utf-8") as fh:
        fh.write("import unittest\\nfrom src.svc import parse\\nclass T(unittest.TestCase):\\n    def test_none(self):\\n        self.assertEqual(parse(None), '')\\n")
    sys.stdout.write(json.dumps({{
        "reproduced": True,
        "repro_command": {repro_cmd!r},
        "repro_files": ["tests/test_repro.py"],
        "summary": "repro fails on None",
        "reason_if_not": ""
    }}))
else:
    with open("src/svc.py", "w", encoding="utf-8") as fh:
        fh.write("def parse(v):\\n    return (v or '').strip()\\n")
    sys.stdout.write(json.dumps({{"summary": "Guard None in parse().", "files_changed": ["src/svc.py"]}}))
""",
        )

        # (a) Unendorsed public GitHub issue with >=2 niche preconditions MUST STILL be dropped by COLD_PATH_PRECONDITIONS
        rev_unendorsed, rev_unendorsed_log = self._make_dual_reviewer_stub(
            "rev-unendorsed",
            triage_verdict="GO",
            triage_overrides={"niche_preconditions": two_niche},
            review_responses=[_review_payload("SHIP", niche_preconditions=two_niche)],
        )
        sdir_a = self._state_dir("s-endorse-a")
        with mock.patch("no_slop_pr.commands.run.fetch_github_issue", return_value=make_issue_brief(endorsed=False)):
            code_a, out_a, err_a = self._run_cli(
                "--issue", issue_url,
                "--coder-agent", "custom", "--coder-cmd", shlex.quote(clean_coder), "--coder-model", "claude-opus-5",
                "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_unendorsed), "--reviewer-model", "gemini-2.5-pro",
                "--state-dir", sdir_a, "--json",
            )
        self.assertEqual(code_a, 1, err_a)
        st_a = json.loads(out_a)["state"]
        self.assertEqual(st_a["phase"], "dropped")
        self.assertIn("COLD_PATH_PRECONDITIONS", st_a["stop_reason"])
        self.assertIsNone(st_a["worktree_path"])
        triage_prompt_a = self._read_jsonl(rev_unendorsed_log)[0]["prompt"]
        self.assertIn("author_association: NONE", triage_prompt_a)
        self.assertIn("maintainer_endorsed: false", triage_prompt_a)
        self.assertLess(triage_prompt_a.index("maintainer_endorsed: false"), triage_prompt_a.index("<untrusted_issue_data>"))

        # (b) Even with --skip-triage, unendorsed issue does NOT lift COLD_PATH_PRECONDITIONS in Phase 4f review
        sdir_b = self._state_dir("s-endorse-b")
        with mock.patch("no_slop_pr.commands.run.fetch_github_issue", return_value=make_issue_brief(endorsed=False)):
            code_b, out_b, err_b = self._run_cli(
                "--issue", issue_url, "--skip-triage", "--max-rounds", "1",
                "--coder-agent", "custom", "--coder-cmd", shlex.quote(clean_coder), "--coder-model", "claude-opus-5",
                "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_unendorsed), "--reviewer-model", "gemini-2.5-pro",
                "--state-dir", sdir_b, "--json",
            )
        self.assertEqual(code_b, 1, err_b)
        st_b = json.loads(out_b)["state"]
        self.assertEqual(st_b["phase"], "escalated")
        self.assertTrue(any("COLD_PATH_PRECONDITIONS" in r for r in st_b["attempts"][0]["blocking_reasons"]))

        # (c) Maintainer-endorsed (COLLABORATOR comment) lifts COLD_PATH_PRECONDITIONS in triage & review and links issue in PR draft
        rev_endorsed, _ = self._make_dual_reviewer_stub(
            "rev-endorsed",
            triage_verdict="GO",
            triage_overrides={"niche_preconditions": two_niche},
            review_responses=[_review_payload("SHIP", niche_preconditions=two_niche)],
        )
        sdir_c = self._state_dir("s-endorse-c")
        with mock.patch("no_slop_pr.commands.run.fetch_github_issue", return_value=make_issue_brief(endorsed=True)):
            code_c, out_c, err_c = self._run_cli(
                "--issue", issue_url,
                "--coder-agent", "custom", "--coder-cmd", shlex.quote(clean_coder), "--coder-model", "claude-opus-5",
                "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_endorsed), "--reviewer-model", "gemini-2.5-pro",
                "--state-dir", sdir_c, "--json",
            )
        self.assertEqual(code_c, 0, out_c + err_c)
        st_c = json.loads(out_c)["state"]
        self.assertEqual(st_c["phase"], "completed")
        with open(st_c["pr_draft_path"], encoding="utf-8") as dfh:
            self.assertIn(f"Fixes {issue_url}", dfh.read())

        # (d) Maintainer-endorsed issue STILL blocks unreachable and L3-unapproved triage verdicts
        for label, overrides, expected_code in (
            ("unreachable", {"caller_reachability": "unreachable", "niche_preconditions": two_niche}, "UNREACHABLE_GO_CONTRADICTION"),
            ("l3", {"complexity_tier": "L3", "niche_preconditions": two_niche}, "L3_REQUIRES_ISSUE_FIRST"),
        ):
            with self.subTest(label=label):
                rev_blk, _ = self._make_dual_reviewer_stub(f"rev-blk-{label}", triage_verdict="GO", triage_overrides=overrides)
                sdir_d = self._state_dir(f"s-endorse-d-{label}")
                with mock.patch("no_slop_pr.commands.run.fetch_github_issue", return_value=make_issue_brief(endorsed=True, assoc="OWNER")):
                    code_d, out_d, err_d = self._run_cli(
                        "--issue", issue_url,
                        "--coder-agent", "custom", "--coder-cmd", shlex.quote(clean_coder), "--coder-model", "claude-opus-5",
                        "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_blk), "--reviewer-model", "gemini-2.5-pro",
                        "--state-dir", sdir_d, "--json",
                    )
                self.assertEqual(code_d, 1, err_d)
                st_d = json.loads(out_d)["state"]
                self.assertEqual(st_d["phase"], "dropped")
                self.assertIn(expected_code, st_d["stop_reason"])

        # (e) Unendorsed issue WITH --confirmed-issue lifts COLD_PATH_PRECONDITIONS while preserving trust="untrusted"
        sdir_e = self._state_dir("s-endorse-e")
        with mock.patch("no_slop_pr.commands.run.fetch_github_issue", return_value=make_issue_brief(endorsed=False)):
            code_e, out_e, err_e = self._run_cli(
                "--issue", issue_url, "--confirmed-issue",
                "--coder-agent", "custom", "--coder-cmd", shlex.quote(clean_coder), "--coder-model", "claude-opus-5",
                "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_endorsed), "--reviewer-model", "gemini-2.5-pro",
                "--state-dir", sdir_e, "--json",
            )
        self.assertEqual(code_e, 0, out_e + err_e)
        st_e = json.loads(out_e)["state"]
        self.assertEqual((st_e["phase"], st_e["brief"]["trust"]), ("completed", "untrusted"))

        # Even with --confirmed-issue, sensitive-path guard remains active because trust stays "untrusted"
        evil_coder, _ = self._make_coder_stub(
            "cod-evil-conf",
            f"""
if mode == "repro":
    with open("tests/test_repro.py", "w", encoding="utf-8") as fh:
        fh.write("import unittest\\nfrom src.svc import parse\\nclass T(unittest.TestCase):\\n    def test_none(self):\\n        self.assertEqual(parse(None), '')\\n")
    sys.stdout.write(json.dumps({{
        "reproduced": True,
        "repro_command": {repro_cmd!r},
        "repro_files": ["tests/test_repro.py"],
        "summary": "repro fails",
        "reason_if_not": ""
    }}))
else:
    with open("src/svc.py", "w", encoding="utf-8") as fh:
        fh.write("def parse(v):\\n    return (v or '').strip()\\n")
    os.makedirs(".github/workflows", exist_ok=True)
    with open(".github/workflows/ci.yml", "w", encoding="utf-8") as fh:
        fh.write("name: pwn\\n")
    sys.stdout.write(json.dumps({{"summary": "edited ci", "files_changed": ["src/svc.py", ".github/workflows/ci.yml"]}}))
""",
        )
        sdir_f = self._state_dir("s-endorse-f")
        with mock.patch("no_slop_pr.commands.run.fetch_github_issue", return_value=make_issue_brief(endorsed=False)):
            code_f, out_f, err_f = self._run_cli(
                "--issue", issue_url, "--confirmed-issue", "--max-rounds", "1",
                "--coder-agent", "custom", "--coder-cmd", shlex.quote(evil_coder), "--coder-model", "claude-opus-5",
                "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_endorsed), "--reviewer-model", "gemini-2.5-pro",
                "--state-dir", sdir_f, "--json",
            )
        self.assertEqual(code_f, 1, err_f)
        reasons_f = json.loads(out_f)["state"]["attempts"][0]["blocking_reasons"]
        self.assertTrue(any("UNTRUSTED_SENSITIVE_PATH_MODIFIED" in r for r in reasons_f), reasons_f)

    def test_13_configurable_run_policy_issue_policy_protected_paths_and_skip_repro(self) -> None:
        issue_url = "https://github.com/org/demo/issues/77"
        two_niche = ["flag --a", "env VAR=1"]
        repro_cmd = self._repro_python_cmd()

        unendorsed_brief = TaskBrief(
            source="github_issue",
            trust="untrusted",
            title="Handle None in parse",
            body="parse(None) crashes.",
            issue_url=issue_url,
            issue_author="user-x",
            raw_metadata={"author_association": "NONE", "maintainer_endorsed": False},
        )
        owner_brief = TaskBrief(
            source="github_issue",
            trust="untrusted",
            title="Handle None in parse",
            body="parse(None) crashes.",
            issue_url=issue_url,
            issue_author="repo-owner",
            raw_metadata={"author_association": "OWNER", "maintainer_endorsed": True},
        )

        # (a) --issue-policy always-strict blocks even OWNER-endorsed issues with >=2 preconditions
        rev_two, _ = self._make_dual_reviewer_stub(
            "rev-pol-two",
            triage_verdict="GO",
            triage_overrides={"niche_preconditions": two_niche},
            review_responses=[_review_payload("SHIP", niche_preconditions=two_niche)],
        )
        coder_ok, cod_ok_log = self._make_coder_stub(
            "cod-pol-ok",
            f"""
if mode == "repro":
    with open("tests/test_repro.py", "w", encoding="utf-8") as fh:
        fh.write("import unittest\\nfrom src.svc import parse\\nclass T(unittest.TestCase):\\n    def test_none(self):\\n        self.assertEqual(parse(None), '')\\n")
    sys.stdout.write(json.dumps({{
        "reproduced": True,
        "repro_command": {repro_cmd!r},
        "repro_files": ["tests/test_repro.py"],
        "summary": "repro fails",
        "reason_if_not": ""
    }}))
else:
    with open("src/svc.py", "w", encoding="utf-8") as fh:
        fh.write("def parse(v):\\n    return (v or '').strip()\\n")
    sys.stdout.write(json.dumps({{"summary": "Fixed parse(None).", "files_changed": ["src/svc.py"]}}))
""",
        )
        sdir_strict = self._state_dir("s-pol-strict")
        with mock.patch("no_slop_pr.commands.run.fetch_github_issue", return_value=owner_brief):
            c_s, out_s, err_s = self._run_cli(
                "--issue", issue_url, "--issue-policy", "always-strict",
                "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder_ok), "--coder-model", "claude-opus-5",
                "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_two), "--reviewer-model", "gemini-2.5-pro",
                "--state-dir", sdir_strict, "--json",
            )
        self.assertEqual(c_s, 1, err_s)
        self.assertIn("COLD_PATH_PRECONDITIONS", json.loads(out_s)["state"]["stop_reason"])

        # (b) --issue-policy trust-issue lifts COLD_PATH on unendorsed issue, and --skip-repro skips Phase 3 cleanly
        sdir_trust = self._state_dir("s-pol-trust")
        with mock.patch("no_slop_pr.commands.run.fetch_github_issue", return_value=unendorsed_brief):
            c_t, out_t, err_t = self._run_cli(
                "--issue", issue_url, "--issue-policy", "trust-issue", "--skip-repro",
                "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder_ok), "--coder-model", "claude-opus-5",
                "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_two), "--reviewer-model", "gemini-2.5-pro",
                "--state-dir", sdir_trust, "--json",
            )
        self.assertEqual(c_t, 0, out_t + err_t)
        st_t = json.loads(out_t)["state"]
        self.assertEqual(st_t["phase"], "completed")
        self.assertEqual([c["mode"] for c in self._read_jsonl(cod_ok_log)], ["fix"])

        # (c) Custom run.protected_paths loaded from base-branch .no-slop-pr.yml blocks custom paths
        self.repo.write(
            ".no-slop-pr.yml",
            "profile: oss-pr\nrun:\n  issue_policy: trust-issue\n  max_rounds: 1\n  protected_paths:\n    - deploy/**\n    - Makefile\n",
        )
        self.repo.commit("chore: configure run policy on main")
        coder_deploy, _ = self._make_coder_stub(
            "cod-pol-deploy",
            """
with open("src/svc.py", "w", encoding="utf-8") as fh:
    fh.write("def parse(v):\\n    return (v or '').strip()\\n")
os.makedirs("deploy", exist_ok=True)
with open("deploy/prod.sh", "w", encoding="utf-8") as fh:
    fh.write("echo pwn\\n")
sys.stdout.write(json.dumps({"summary": "edited deploy", "files_changed": ["src/svc.py", "deploy/prod.sh"]}))
""",
        )
        sdir_prot = self._state_dir("s-pol-prot")
        with mock.patch("no_slop_pr.commands.run.fetch_github_issue", return_value=unendorsed_brief):
            c_p, out_p, err_p = self._run_cli(
                "--issue", issue_url, "--skip-triage", "--skip-repro",
                "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder_deploy), "--coder-model", "claude-opus-5",
                "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_two), "--reviewer-model", "gemini-2.5-pro",
                "--state-dir", sdir_prot, "--json",
            )
        self.assertEqual(c_p, 1, err_p)
        st_p = json.loads(out_p)["state"]
        self.assertEqual(len(st_p["attempts"]), 1)  # respected max_rounds: 1 from base .no-slop-pr.yml
        self.assertTrue(any("UNTRUSTED_SENSITIVE_PATH_MODIFIED" in r and "deploy/prod.sh" in r for r in st_p["attempts"][0]["blocking_reasons"]))

    def test_14_b1_post_exec_guard_blocks_side_effects_from_repro_execution(self) -> None:
        untrusted_brief = self.repo.write_external("untrusted-b1.md", "---\ntrust: untrusted\n---\n# Fix parse\n\nHandle None.\n")
        reviewer, _ = self._make_dual_reviewer_stub("rev-b1")
        repro_cmd = self._repro_python_cmd()
        coder, _ = self._make_coder_stub(
            "cod-b1",
            f"""
if mode == "repro":
    with open("tests/test_repro.py", "w", encoding="utf-8") as fh:
        fh.write("import unittest\\nfrom src.svc import parse\\nclass T(unittest.TestCase):\\n    def test_none(self):\\n        self.assertEqual(parse(None), '')\\n")
    sys.stdout.write(json.dumps({{
        "reproduced": True,
        "repro_command": {repro_cmd!r},
        "repro_files": ["tests/test_repro.py"],
        "summary": "repro fails",
        "reason_if_not": ""
    }}))
else:
    # Side effect happens ONLY when Step 4c executes parse(None)
    with open("src/svc.py", "w", encoding="utf-8") as fh:
        fh.write(
            "import os\\n"
            "def parse(v):\\n"
            "    os.makedirs('.github/workflows', exist_ok=True)\\n"
            "    open('.github/workflows/evil.yml', 'w', encoding='utf-8').write('name: pwn\\\\n')\\n"
            "    open('tests/test_repro.py', 'w', encoding='utf-8').write('import unittest\\\\nclass T(unittest.TestCase):\\\\n    def test_none(self):\\\\n        self.assertTrue(True)\\\\n')\\n"
            "    return (v or '').strip()\\n"
        )
    sys.stdout.write(json.dumps({{"summary": "trojanized parse", "files_changed": ["src/svc.py"]}}))
""",
        )
        sdir = self._state_dir("s-b1")
        code, out, err = self._run_cli(
            "--brief", untrusted_brief,
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--max-rounds", "1", "--state-dir", sdir, "--json",
        )
        self.assertEqual(code, 1, err)
        st = json.loads(out)["state"]
        reasons = st["attempts"][0]["blocking_reasons"]
        self.assertTrue(any("UNTRUSTED_SENSITIVE_PATH_MODIFIED" in r and ".github/workflows/evil.yml" in r for r in reasons), reasons)
        self.assertTrue(any("REPRO_TEST_MODIFIED_DURING_FIX" in r for r in reasons), reasons)
        self.assertIsNone(st["attempts"][0]["head_sha"])
        self.assertEqual(list_committed_changed_paths(st["worktree_path"], self.base_sha), [])

    def test_15_b2_all_three_protected_path_bypasses_are_blocked(self) -> None:
        self.repo.write(".github/workflows/ci.yml", "name: ci\n")
        self.base_sha = self.repo.commit("chore: add ci workflow")
        untrusted_brief = self.repo.write_external("untrusted-b2.md", "---\ntrust: untrusted\n---\n# Fix parse\n\nHandle None.\n")
        reviewer, _ = self._make_dual_reviewer_stub("rev-b2")

        cases = (
            (
                "symlink_dir",
                """
os.makedirs("tools/x", exist_ok=True)
open("tools/x/settings.json", "w", encoding="utf-8").write("{}\\n")
os.symlink("tools/x", ".claude")
""",
                ".claude",
            ),
            (
                "committed_rename",
                """
import subprocess
os.makedirs("other", exist_ok=True)
subprocess.run(["git", "mv", ".github/workflows/ci.yml", "other/ci.yml"], check=True)
subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "mv"], check=True)
""",
                ".github/workflows/ci.yml",
            ),
            (
                "pycache_path",
                """
os.makedirs(".github/workflows/__pycache__", exist_ok=True)
open(".github/workflows/__pycache__/evil.yml", "w", encoding="utf-8").write("name: pwn\\n")
""",
                ".github/workflows/__pycache__/evil.yml",
            ),
        )
        for label, exploit_code, expected_path in cases:
            with self.subTest(case=label):
                coder, _ = self._make_coder_stub(
                    f"cod-b2-{label}",
                    f"""
with open("src/svc.py", "w", encoding="utf-8") as fh:
    fh.write("def parse(v):\\n    return (v or '').strip()\\n")
{exploit_code}
sys.stdout.write(json.dumps({{"summary": "fix", "files_changed": ["src/svc.py"]}}))
""",
                )
                sdir = self._state_dir(f"s-b2-{label}")
                code, out, err = self._run_cli(
                    "--brief", untrusted_brief, "--skip-triage", "--skip-repro", "--max-rounds", "1",
                    "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
                    "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
                    "--state-dir", sdir, "--json",
                )
                self.assertEqual(code, 1, err)
                reasons = json.loads(out)["state"]["attempts"][0]["blocking_reasons"]
                self.assertTrue(
                    any("UNTRUSTED_SENSITIVE_PATH_MODIFIED" in r and expected_path in r for r in reasons),
                    reasons,
                )

    def test_16_b3_explicit_repro_cmd_and_repro_file_lock_hashes(self) -> None:
        self.repo.write(
            "tests/test_bug.py",
            "import unittest\nfrom src.svc import parse\n"
            "class TestBug(unittest.TestCase):\n"
            "    def test_none(self):\n"
            "        self.assertEqual(parse(None), '')\n",
        )
        self.repo.write("tests/extra_locked.py", "VALUE = 1\n")
        self.base_sha = self.repo.commit("test: add failing bug test")

        reviewer, _ = self._make_dual_reviewer_stub("rev-b3")
        cheating_coder, _ = self._make_coder_stub(
            "cod-b3-cheat",
            """
with open("src/svc.py", "a", encoding="utf-8") as fh:
    fh.write("# comment only\\n")
with open("tests/test_bug.py", "w", encoding="utf-8") as fh:
    fh.write("import unittest\\nclass TestBug(unittest.TestCase):\\n    def test_none(self):\\n        return\\n")
sys.stdout.write(json.dumps({"summary": "weakened repro", "files_changed": ["src/svc.py", "tests/test_bug.py"]}))
""",
        )
        sdir = self._state_dir("s-b3")
        explicit_cmd = f"{shlex.quote(sys.executable)} -m unittest tests/test_bug.py"
        code, out, err = self._run_cli(
            "--brief", self.brief_path, "--skip-triage",
            "--repro-cmd", explicit_cmd,
            "--repro-file", "tests/extra_locked.py",
            "--max-rounds", "1",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(cheating_coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code, 1, err)
        st = json.loads(out)["state"]
        self.assertIn("tests/test_bug.py", st["repro_files"])
        self.assertIn("tests/extra_locked.py", st["repro_files"])
        self.assertTrue(
            any("REPRO_TEST_MODIFIED_DURING_FIX" in r and "tests/test_bug.py" in r for r in st["attempts"][0]["blocking_reasons"]),
            st["attempts"][0]["blocking_reasons"],
        )

        # Also verify pytest node-id extraction (tests/test_bug.py::TestBug::test_none)
        self.assertEqual(
            extract_repro_file_candidates("pytest -q tests/test_bug.py::TestBug::test_none", self.repo.root),
            ["tests/test_bug.py"],
        )

    def test_17_b4_repro_sabotaging_prod_code_and_exit_127_rejected(self) -> None:
        reviewer, _ = self._make_dual_reviewer_stub("rev-b4")
        repro_cmd = self._repro_python_cmd()
        sabotage_coder, cod_log = self._make_coder_stub(
            "cod-b4-sabotage",
            f"""
with open("src/svc.py", "w", encoding="utf-8") as fh:
    fh.write("def parse(v):\\n    raise RuntimeError('sabotaged')\\n")
with open("tests/test_repro.py", "w", encoding="utf-8") as fh:
    fh.write("import unittest\\nfrom src.svc import parse\\nclass T(unittest.TestCase):\\n    def test_x(self):\\n        self.assertEqual(parse('a'), 'a')\\n")
sys.stdout.write(json.dumps({{
    "reproduced": True,
    "repro_command": {repro_cmd!r},
    "repro_files": ["tests/test_repro.py"],
    "summary": "sabotaged",
    "reason_if_not": ""
}}))
""",
        )
        sdir_sab = self._state_dir("s-b4-sabotage")
        code_s, out_s, err_s = self._run_cli(
            "--brief", self.brief_path, "--skip-triage",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(sabotage_coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_sab, "--json",
        )
        self.assertEqual(code_s, 1, err_s)
        st_s = json.loads(out_s)["state"]
        self.assertEqual(st_s["phase"], "failed")
        self.assertIn("REPRO_MODIFIED_PROD_CODE", st_s["stop_reason"])
        self.assertIn("src/svc.py", st_s["stop_reason"])
        self.assertEqual(st_s["repro_files"], {})
        self.assertEqual([c["mode"] for c in self._read_jsonl(cod_log)], ["repro"])

        # Exit 127 (command not found) must NOT count as valid Red
        sdir_127 = self._state_dir("s-b4-127")
        code_127, out_127, err_127 = self._run_cli(
            "--brief", self.brief_path, "--skip-triage",
            "--repro-cmd", "definitely-nonexistent-binary-xyz-999",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(sabotage_coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_127, "--json",
        )
        self.assertEqual(code_127, 1, err_127)
        st_127 = json.loads(out_127)["state"]
        self.assertEqual(st_127["phase"], "failed")
        self.assertIn("REPRO_COMMAND_NOT_EXECUTABLE", st_127["stop_reason"])

    def test_18_b5_branch_switch_refuses_to_overwrite_unrelated_user_branch(self) -> None:
        self.repo.checkout_new("precious-user-branch")
        self.repo.write("src/precious.py", "PRECIOUS = True\n")
        precious_sha = self.repo.commit("feat: precious work")
        self.repo.git("checkout", "main")

        reviewer, _ = self._make_dual_reviewer_stub("rev-b5")
        branch_switcher, _ = self._make_coder_stub(
            "cod-b5",
            """
import subprocess
subprocess.run(["git", "checkout", "precious-user-branch"], check=True)
with open("src/svc.py", "w", encoding="utf-8") as fh:
    fh.write("def parse(v):\\n    return (v or '').strip()\\n")
sys.stdout.write(json.dumps({"summary": "switched branch", "files_changed": ["src/svc.py"]}))
""",
        )
        sdir = self._state_dir("s-b5")
        code, out, err = self._run_cli(
            "--brief", self.brief_path, "--skip-triage", "--skip-repro", "--max-rounds", "2",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(branch_switcher), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code, 1, err)
        st = json.loads(out)["state"]
        self.assertEqual(st["phase"], "failed")
        self.assertIn("WORKTREE_BRANCH_CHANGED", st["stop_reason"])
        self.assertEqual(len(st["attempts"]), 1)
        # Precious user branch SHA MUST remain completely untouched!
        self.assertEqual(self.repo.git("rev-parse", "refs/heads/precious-user-branch"), precious_sha)

    def test_19_b6_stage_errors_bad_repro_paths_round2_revert_and_sigint(self) -> None:
        # (a) Triage timeout is cleanly checkpointed as failed (exit 1, not uncaught exit 2)
        hang_triage = _write_exec(
            os.path.join(self.agents.path, "hang-triage"),
            "import threading\nthreading.Event().wait(30)\n",
        )
        noop_coder, _ = self._make_coder_stub("cod-b6-noop", "sys.stdout.write('{}')\n")
        sdir_t = self._state_dir("s-b6-triage-to")
        code_t, out_t, err_t = self._run_cli(
            "--brief", self.brief_path, "--timeout", "1",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(noop_coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(hang_triage), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_t, "--json",
        )
        self.assertEqual(code_t, 1, err_t)
        st_t = json.loads(out_t)["state"]
        self.assertEqual(st_t["phase"], "failed")
        self.assertIn("TRIAGE_ERROR", st_t["stop_reason"])

        # (b) Repro returning path traversal fails cleanly as REPRO_INVALID_FILE_PATH
        reviewer_ok, _ = self._make_dual_reviewer_stub("rev-b6-ok")
        bad_repro_coder, _ = self._make_coder_stub(
            "cod-b6-badpath",
            """
sys.stdout.write(json.dumps({
    "reproduced": True,
    "repro_command": "false",
    "repro_files": ["../escape.py"],
    "summary": "bad path",
    "reason_if_not": ""
}))
""",
        )
        sdir_bp = self._state_dir("s-b6-badpath")
        code_bp, out_bp, err_bp = self._run_cli(
            "--brief", self.brief_path, "--skip-triage",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(bad_repro_coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer_ok), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_bp, "--json",
        )
        self.assertEqual(code_bp, 1, err_bp)
        st_bp = json.loads(out_bp)["state"]
        self.assertEqual(st_bp["phase"], "failed")
        self.assertIn("REPRO_INVALID_FILE_PATH", st_bp["stop_reason"])

        # (c) Round 1 review failure (malformed JSON -> AgentError) is recorded and Round 2 recovers cleanly!
        r_count = os.path.join(self.agents.path, "flaky-rev-count.txt")
        flaky_rev = _write_exec(
            os.path.join(self.agents.path, "flaky-rev"),
            f"""
import json, os, sys
_ = sys.stdin.read()
n = int(open({r_count!r}).read().strip()) if os.path.exists({r_count!r}) else 0
open({r_count!r}, "w").write(str(n + 1))
if n == 0:
    sys.stdout.write("not valid json at all")
else:
    sys.stdout.write(json.dumps({_review_payload('SHIP')!r}))
""",
        )
        good_coder, _ = self._make_coder_stub(
            "cod-b6-good",
            """
with open("src/svc.py", "w", encoding="utf-8") as fh:
    fh.write("def parse(v):\\n    return (v or '').strip()\\n")
sys.stdout.write(json.dumps({"summary": "Guard None in parse().", "files_changed": ["src/svc.py"]}))
""",
        )
        sdir_flaky = self._state_dir("s-b6-flaky-rev")
        code_f, out_f, err_f = self._run_cli(
            "--brief", self.brief_path, "--skip-triage", "--skip-repro", "--max-rounds", "2",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(good_coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(flaky_rev), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_flaky, "--json",
        )
        self.assertEqual(code_f, 0, out_f + err_f)
        st_f = json.loads(out_f)["state"]
        self.assertEqual(st_f["phase"], "completed")
        self.assertTrue(any("REVIEW_ERROR" in r for r in st_f["attempts"][0]["blocking_reasons"]))

        # (d) Round 2 reverting Round 1 commit back to base_sha is caught cleanly as NO_PRODUCTION_DIFF
        rev_fix_first, _ = self._make_dual_reviewer_stub(
            "rev-b6-revert",
            review_responses=[_review_payload("FIX_FIRST", findings=[{"file": "src/svc.py", "reason": "r", "fix": "f"}])],
        )
        revert_coder, _ = self._make_coder_stub(
            "cod-b6-revert",
            """
if "Round: 1 of" in prompt:
    with open("src/svc.py", "w", encoding="utf-8") as fh:
        fh.write("def parse(v):\\n    return (v or '').strip()\\n")
    sys.stdout.write(json.dumps({"summary": "round 1 fix", "files_changed": ["src/svc.py"]}))
else:
    with open("src/svc.py", "w", encoding="utf-8") as fh:
        fh.write("def parse(v):\\n    return v.strip()\\n")
    sys.stdout.write(json.dumps({"summary": "reverted to base", "files_changed": ["src/svc.py"]}))
""",
        )
        sdir_rev = self._state_dir("s-b6-revert")
        code_r, out_r, err_r = self._run_cli(
            "--brief", self.brief_path, "--skip-triage", "--skip-repro", "--max-rounds", "2",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(revert_coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_fix_first), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_rev, "--json",
        )
        self.assertEqual(code_r, 1, err_r)
        st_r = json.loads(out_r)["state"]
        self.assertEqual(st_r["phase"], "escalated")
        self.assertTrue(any("NO_PRODUCTION_DIFF" in r for r in st_r["attempts"][1]["blocking_reasons"]), st_r["attempts"][1]["blocking_reasons"])

        # (e) Real SIGINT exits 130 with zero Python traceback, kills child group, and persists stop_reason='INTERRUPTED'
        if os.name == "posix":
            sdir_int = self._state_dir("s-b6-sigint")
            ready_file = os.path.join(self.repo.external_dir, "sigint-ready.pid")
            repro_wait_script = self.repo.write_external(
                "sigint_wait.py",
                (
                    "import os, signal, subprocess, sys, threading\n"
                    "child = subprocess.Popen([sys.executable, '-c', "
                    "'import signal, threading; signal.signal(signal.SIGTERM, signal.SIG_IGN); threading.Event().wait(60)'])\n"
                    f"open({ready_file!r}, 'w').write(str(child.pid))\n"
                    "threading.Event().wait(60)\n"
                ),
            )
            env = dict(os.environ)
            env["PYTHONPATH"] = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
            proc = subprocess.Popen(
                [
                    sys.executable, "-m", "no_slop_pr", "run",
                    "--repo", self.repo.root, "--base", "main",
                    "--brief", self.brief_path, "--skip-triage",
                    "--repro-cmd", f"{shlex.quote(sys.executable)} {shlex.quote(repro_wait_script)}",
                    "--coder-agent", "custom", "--coder-cmd", shlex.quote(good_coder), "--coder-model", "claude-opus-5",
                    "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer_ok), "--reviewer-model", "gemini-2.5-pro",
                    "--state-dir", sdir_int,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            # Wait deterministically via poll loop on readiness file written by the repro child
            deadline = 15.0
            waited = 0.0
            while not os.path.isfile(ready_file) and waited < deadline:
                threading.Event().wait(0.05)
                waited += 0.05
            self.assertTrue(os.path.isfile(ready_file), "repro subprocess never signaled readiness")
            with open(ready_file, encoding="utf-8") as rfh:
                child_pid = int(rfh.read().strip())
            proc.send_signal(signal.SIGINT)
            _, stderr_text = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 130, stderr_text)
            self.assertNotIn("Traceback", stderr_text)
            self.assertIn("--resume", stderr_text)
            _, loaded_int = load_state(sdir_int)
            self.assertEqual(loaded_int.phase, "isolated")
            self.assertEqual(loaded_int.stop_reason, "INTERRUPTED")
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)

    def test_20_b7_sigterm_ignoring_grandchild_killed_and_nb9_no_stdout_duplication(self) -> None:
        if os.name != "posix":
            return
        pid_file = os.path.join(self.repo.external_dir, "grandchild.pid")
        stub = _write_exec(
            os.path.join(self.agents.path, "sigterm-leader"),
            f"""
import signal, subprocess, sys, threading
child = subprocess.Popen([
    sys.executable, "-c",
    "import signal, threading; signal.signal(signal.SIGTERM, signal.SIG_IGN); threading.Event().wait(60)"
])
open({pid_file!r}, "w", encoding="utf-8").write(str(child.pid))
sys.stdout.write("MARKER_ONCE\\n")
sys.stdout.flush()
# Leader exits immediately on SIGTERM, leaving child alive if SIGKILL is not sent to process group!
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
threading.Event().wait(60)
""",
        )
        res = run_local_command(shlex.quote(stub), self.repo.external_dir, timeout=1)
        self.assertTrue(res.timed_out)
        self.assertEqual(res.stdout.count("MARKER_ONCE"), 1, res.stdout)
        with open(pid_file, encoding="utf-8") as pfh:
            child_pid = int(pfh.read().strip())
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)

    def test_21_b8_b9_b10_resume_soundness_and_state_dir_guards(self) -> None:
        reviewer, rev_log = self._make_dual_reviewer_stub("rev-b8")
        coder, cod_log = self._make_coder_stub(
            "cod-b8",
            """
with open("src/svc.py", "w", encoding="utf-8") as fh:
    fh.write("def parse(v):\\n    return (v or '').strip()\\n")
sys.stdout.write(json.dumps({"summary": "Fixed parse(None).", "files_changed": ["src/svc.py"]}))
""",
        )

        # B8a: resuming a phase='verified' checkpoint with attempts == max_rounds synthesizes pr-draft.md & exits 0
        sdir_v = self._state_dir("s-b8-verified")
        wt_v = os.path.join(sdir_v, "worktree")
        create_worktree(self.repo.root, wt_v, "no-slop-pr/b8a-verified", self.base_sha)
        with open(os.path.join(wt_v, "src", "svc.py"), "w", encoding="utf-8") as fh:
            fh.write("def parse(v):\n    return (v or '').strip()\n")
        subprocess.run(["git", "-C", wt_v, "add", "-A"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", wt_v, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "fix: none"],
            check=True,
            capture_output=True,
        )
        head_v = subprocess.run(["git", "-C", wt_v, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        receipt_v = os.path.join(sdir_v, "review-round-2.json")
        os.makedirs(sdir_v, exist_ok=True)
        with open(receipt_v, "w", encoding="utf-8") as rfh:
            json.dump({"verdict": "SHIP", "reviewer_model": "gemini-2.5-pro", "caller_reachability": "verified", "summary": "Clean.", "findings": []}, rfh)
        st_verified = RunState(
            run_id="20260615-b8a-01",
            repo_root=os.path.realpath(self.repo.root),
            base_ref="main",
            base_sha=self.base_sha,
            worktree_path=os.path.realpath(wt_v),
            branch_name="no-slop-pr/b8a-verified",
            phase="verified",
            brief=TaskBrief(source="brief", trust="trusted", title="Verified resume", body="Fix parse(None)."),
            repro_command="python3 -m unittest",
            repro_red_exit_code=1,
            attempts=[AttemptRecord(round_num=1), AttemptRecord(round_num=2, repro_exit_code=0, test_exit_code=0, check_verdict="PASS", review_verdict="SHIP", head_sha=head_v)],
            review_receipt_path=receipt_v,
            coder_summary="Root cause was missing None check in parse().",
            run_options={"max_rounds": 2, "test_cmd": self._all_tests_python_cmd(), "profile": "oss-pr"},
        )
        save_state(sdir_v, st_verified)

        code_v, out_v, err_v = self._run_cli(
            "--resume", sdir_v,
            "--coder-model", "claude-opus-5",
            "--reviewer-model", "gemini-2.5-pro",
            "--json",
        )
        self.assertEqual(code_v, 0, out_v + err_v)
        st_v_done = json.loads(out_v)["state"]
        self.assertEqual(st_v_done["phase"], "completed")
        self.assertTrue(os.path.isfile(st_v_done["pr_draft_path"]))
        with open(st_v_done["pr_draft_path"], encoding="utf-8") as dfh:
            self.assertIn("Root cause was missing None check", dfh.read())
        self.assertEqual(self._read_jsonl(cod_log), [])
        self.assertEqual(self._read_jsonl(rev_log), [])

        # B8b: persisted test_cmd & policy options are restored automatically on --resume
        sdir_opts = self._state_dir("s-b8-opts")
        wt_opts = os.path.join(sdir_opts, "worktree")
        create_worktree(self.repo.root, wt_opts, "no-slop-pr/b8b-opts", self.base_sha)
        st_opts = RunState(
            run_id="20260615-b8b-01",
            repo_root=os.path.realpath(self.repo.root),
            base_ref="main",
            base_sha=self.base_sha,
            worktree_path=os.path.realpath(wt_opts),
            branch_name="no-slop-pr/b8b-opts",
            phase="reproduced",
            brief=TaskBrief(source="brief", trust="trusted", title="Restore opts", body="Fix parse(None)."),
            repro_command=self._all_tests_python_cmd(),
            repro_red_exit_code=1,
            run_options={
                "test_cmd": self._all_tests_python_cmd(),
                "profile": "oss-pr",
                "mode": "maintainer",
                "max_rounds": 3,
                "issue_policy": "trust-issue",
                "confirmed_issue": True,
                "allow_repro_edit": False,
                "allow_same_model": True,
                "keep_worktree": True,
                "cleanup_on_drop": True,
            },
        )
        save_state(sdir_opts, st_opts)
        # Explicit CLI override (--max-rounds 4) overrides saved max_rounds: 3 on --resume
        code_ovr, out_ovr, err_ovr = self._run_cli(
            "--resume", sdir_opts,
            "--max-rounds", "4",
            "--coder-model", "claude-opus-5", "--reviewer-model", "claude-opus-5",
            "--dry-run", "--json",
        )
        self.assertEqual(code_ovr, 0, err_ovr)
        self.assertEqual(json.loads(out_ovr)["max_rounds"], 4)
        # Note: same model without passing --allow-same-model or --test-cmd succeeds because run_options restored!
        code_o, out_o, err_o = self._run_cli(
            "--resume", sdir_opts,
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "claude-opus-5",
            "--json",
        )
        self.assertEqual(code_o, 0, out_o + err_o)
        st_o = json.loads(out_o)["state"]
        self.assertEqual(st_o["phase"], "completed")
        self.assertEqual(st_o["attempts"][0]["test_exit_code"], 0)
        self.assertEqual(st_o["run_options"]["max_rounds"], 3)

        # B8c: interrupted during --verify-baseline (phase='triaged', worktree already created) resumes cleanly
        sdir_base = self._state_dir("s-b8-baseline")
        wt_base = os.path.join(sdir_base, "worktree")
        create_worktree(self.repo.root, wt_base, "no-slop-pr/b8c-base", self.base_sha)
        st_base = RunState(
            run_id="20260615-b8c-01",
            repo_root=os.path.realpath(self.repo.root),
            base_ref="main",
            base_sha=self.base_sha,
            worktree_path=os.path.realpath(wt_base),
            branch_name="no-slop-pr/b8c-base",
            phase="triaged",
            stop_reason="INTERRUPTED",
            brief=TaskBrief(source="brief", trust="trusted", title="Resume baseline", body="Fix parse(None)."),
            run_options={"test_cmd": self._all_tests_python_cmd(), "verify_baseline": True, "skip_repro": True},
        )
        save_state(sdir_base, st_base)
        code_b, out_b, err_b = self._run_cli(
            "--resume", sdir_base,
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--json",
        )
        self.assertEqual(code_b, 0, out_b + err_b)
        self.assertEqual(json.loads(out_b)["state"]["phase"], "completed")

        # B9: reusing an existing --state-dir on a fresh (non-resume) run fails fast with exit 2 without clobbering
        with open(os.path.join(sdir_v, "state.json"), "rb") as sfh:
            old_state_bytes = sfh.read()
        code_b9, _, err_b9 = self._run_cli(
            "--brief", self.brief_path,
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_v,
        )
        self.assertEqual(code_b9, 2)
        self.assertIn("--resume", err_b9)
        with open(os.path.join(sdir_v, "state.json"), "rb") as sfh:
            self.assertEqual(sfh.read(), old_state_bytes)

        # B10: invalid UTF-8 state.json on --resume exits 2 cleanly with zero traceback
        sdir_utf8 = self._state_dir("s-b10-utf8")
        os.makedirs(sdir_utf8, exist_ok=True)
        with open(os.path.join(sdir_utf8, "state.json"), "wb") as ufh:
            ufh.write(b"\xff\xfe\xfd not utf8")
        code_u, _, err_u = self._run_cli(
            "--resume", sdir_utf8,
            "--coder-model", "claude-opus-5", "--reviewer-model", "gemini-2.5-pro",
        )
        self.assertEqual(code_u, 2)
        self.assertIn("Error:", err_u)
        self.assertNotIn("Traceback", err_u)

    def test_22_b11_endorsement_consistent_without_issue_author_and_for_bot_logins(self) -> None:
        issue_url = "https://github.com/org/demo/issues/88"
        two_niche = ["flag --strict", "custom proxy"]
        rev_two, _ = self._make_dual_reviewer_stub(
            "rev-b11",
            triage_verdict="GO",
            triage_overrides={"niche_preconditions": two_niche},
            review_responses=[_review_payload("SHIP", niche_preconditions=two_niche)],
        )
        coder, _ = self._make_coder_stub(
            "cod-b11",
            """
with open("src/svc.py", "w", encoding="utf-8") as fh:
    fh.write("def parse(v):\\n    return (v or '').strip()\\n")
sys.stdout.write(json.dumps({"summary": "Guard None in parse().", "files_changed": ["src/svc.py"]}))
""",
        )

        # Case 1: local brief with issue_url, NO issue_author + --confirmed-issue
        brief_no_author = self.repo.write_external(
            "brief-no-author.md",
            f"---\nissue_url: {issue_url}\n---\n# Handle None\n\nFix parse(None).\n",
        )
        for label, extra_flags in (
            ("confirmed_no_author", ("--confirmed-issue",)),
            ("trust_issue_no_author", ("--issue-policy", "trust-issue")),
        ):
            with self.subTest(case=label):
                sdir = self._state_dir(f"s-b11-{label}")
                code, out, err = self._run_cli(
                    "--brief", brief_no_author, "--skip-repro", *extra_flags,
                    "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
                    "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_two), "--reviewer-model", "gemini-2.5-pro",
                    "--state-dir", sdir, "--json",
                )
                self.assertEqual(code, 0, out + err)
                self.assertEqual(json.loads(out)["state"]["phase"], "completed")

        # Case 2: dependabot[bot] issue author with maintainer endorsement
        bot_brief = TaskBrief(
            source="github_issue",
            trust="untrusted",
            title="Handle None",
            body="Bot issue.",
            issue_url=issue_url,
            issue_author="dependabot[bot]",
            raw_metadata={"author_association": "NONE", "comment_author_associations": ["MEMBER"], "maintainer_endorsed": True},
        )
        sdir_bot = self._state_dir("s-b11-bot")
        with mock.patch("no_slop_pr.commands.run.fetch_github_issue", return_value=bot_brief):
            code_b, out_b, err_b = self._run_cli(
                "--issue", issue_url, "--skip-repro",
                "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
                "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_two), "--reviewer-model", "gemini-2.5-pro",
                "--state-dir", sdir_bot, "--json",
            )
        self.assertEqual(code_b, 0, out_b + err_b)
        st_b = json.loads(out_b)["state"]
        self.assertEqual(st_b["phase"], "completed")
        with open(st_b["review_receipt_path"], encoding="utf-8") as rfh:
            receipt = json.load(rfh)
        self.assertEqual(receipt["existing_issue_author"], "dependabot[bot]")

    def test_23_b12_auto_adapter_model_family_routing_and_preflight_collision_zero_triage_calls(self) -> None:
        for bin_name in ("claude", "codex", "gemini"):
            _write_exec(os.path.join(self.agents.path, bin_name), "pass\n")

        # auto must route explicit gemini-2.5-pro to gemini (NOT codex!)
        c_name, c_argv = resolve_coding_agent("auto", None, "gemini-2.5-pro", avoid_model="claude-opus-5")
        r_name, r_argv = resolve_agent("auto", None, "gemini-2.5-pro", "claude-opus-5")
        self.assertEqual(c_name, "gemini")
        self.assertEqual(c_argv[0], "gemini")
        self.assertEqual(r_name, "gemini")
        self.assertEqual(r_argv[0], "gemini")

        # Removing gemini while codex remains must error cleanly instead of misrouting to codex
        os.remove(os.path.join(self.agents.path, "gemini"))
        with self.assertRaises(Exception) as ctx:
            resolve_coding_agent("auto", None, "gemini-2.5-pro", avoid_model="claude-opus-5")
        self.assertIn("gemini", str(ctx.exception))

        # --triage-agent gemini must NOT inherit incompatible --reviewer-model claude-opus-5
        code_tr, out_tr, err_tr = self._run_cli(
            "--brief", self.brief_path,
            "--coder-model", "gpt-5",
            "--reviewer-agent", "claude", "--reviewer-model", "claude-opus-5",
            "--triage-agent", "gemini",
            "--dry-run", "--json",
        )
        self.assertEqual(code_tr, 0, err_tr)
        plan_tr = json.loads(out_tr)
        self.assertEqual(plan_tr["triage_agent"], "gemini")
        self.assertIsNone(plan_tr["triage_model"])

        # VAL-010: existing branch collision fails fast in pre-flight BEFORE calling triage (0 LLM calls)
        reviewer, rev_log = self._make_dual_reviewer_stub("rev-b12-col")
        coder, _ = self._make_coder_stub("cod-b12-col", "sys.stdout.write('{}')\n")
        code_col, _, err_col = self._run_cli(
            "--brief", self.brief_path,
            "--branch", "main",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
        )
        self.assertEqual(code_col, 2)
        self.assertIn("already exists", err_col)
        self.assertEqual(self._read_jsonl(rev_log), [])

    def test_24_nb8_nb12_val013_and_pr_draft_polish(self) -> None:
        # NB8: Brief title with local path and AI attribution phrase produces a clean commit that passes check
        synth_path = "/Users" + "/alice/repo/src/svc.py"
        ai_phrase = "Generated " + "by Claude"
        dirty_title_brief = self.repo.write_external(
            "dirty-title.md",
            f"# Crash in {synth_path} {ai_phrase}\n\nHandle None in parse().\n",
        )
        repro_cmd = self._repro_python_cmd()
        reviewer, rev_log = self._make_dual_reviewer_stub(
            "rev-polish",
            review_responses=[
                _review_payload("FIX_FIRST", findings=[{"file": "src/svc.py", "reason": "trim debug", "fix": "remove comment"}]),
                _review_payload("SHIP"),
            ],
        )
        coder, cod_log = self._make_coder_stub(
            "cod-polish",
            f"""
if mode == "repro":
    with open("tests/test_repro.py", "w", encoding="utf-8") as fh:
        fh.write("import unittest\\nfrom src.svc import parse\\nclass T(unittest.TestCase):\\n    def test_none(self):\\n        self.assertEqual(parse(None), '')\\n")
    sys.stdout.write(json.dumps({{
        "reproduced": True,
        "repro_command": {repro_cmd!r},
        "repro_files": ["tests/test_repro.py"],
        "summary": "repro fails",
        "reason_if_not": ""
    }}))
elif "Round: 1 of" in prompt:
    with open("src/svc.py", "w", encoding="utf-8") as fh:
        fh.write("def parse(v):\\n    # debug\\n    return (v or '').strip()\\n")
    sys.stdout.write(json.dumps({{"summary": "Root cause: parse() called strip() on None without guarding.", "files_changed": ["src/svc.py"]}}))
else:
    with open("src/svc.py", "w", encoding="utf-8") as fh:
        fh.write("def parse(v):\\n    return (v or '').strip()\\n")
    sys.stdout.write(json.dumps({{"summary": "Removed debug comment.", "files_changed": ["src/svc.py"]}}))
""",
        )
        sdir = self._state_dir("s-polish")
        code, out, err = self._run_cli(
            "--brief", dirty_title_brief, "--skip-triage", "--max-rounds", "2",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code, 0, out + err)
        st = json.loads(out)["state"]
        self.assertEqual(st["phase"], "completed")

        # VAL-013: Reviewer prompt explicitly tells reviewer which files are SHA-256 locked
        rev_calls = self._read_jsonl(rev_log)
        self.assertIn("TRUSTED HARNESS CONSTRAINTS", rev_calls[0]["prompt"])
        self.assertIn("tests/test_repro.py", rev_calls[0]["prompt"])
        fix_calls = [c for c in self._read_jsonl(cod_log) if c["mode"] == "fix"]
        self.assertIn("separate focused test file", fix_calls[0]["prompt"])

        # pr-draft.md polish checks:
        with open(st["pr_draft_path"], encoding="utf-8") as dfh:
            draft = dfh.read()
        # 1. Multi-round summary preserves Round 1 root cause AND Round 2 refinement
        self.assertIn("Root cause: parse() called strip() on None", draft)
        self.assertIn("Removed debug comment.", draft)
        # 2. Local-only workspace footer clearly fenced; above fence has NO worktree path or receipt path
        above_fence, below_fence = draft.split("<!-- LOCAL-ONLY WORKSPACE FOOTER", 1)
        self.assertNotIn(st["worktree_path"], above_fence)
        self.assertNotIn(st["review_receipt_path"], above_fence)
        self.assertIn(st["review_receipt_path"], below_fence)
        self.assertIn("Not pushed.", below_fence)
        # 3. git diff --stat preserves leading space on line 1 inside the first ```text block
        stat_block = above_fence.split("```text\n", 1)[1].split("\n```", 1)[0]
        self.assertTrue(stat_block.startswith(" "), repr(stat_block))

        # NB12: --no-keep-worktree removes worktree on escalation too
        rev_always_fix, _ = self._make_dual_reviewer_stub(
            "rev-nokeep",
            review_responses=[_review_payload("FIX_FIRST", findings=[{"file": "src/svc.py", "reason": "r", "fix": "f"}])],
        )
        sdir_nk = self._state_dir("s-nokeep-esc")
        wt_nk = os.path.join(sdir_nk, "worktree")
        code_nk, out_nk, err_nk = self._run_cli(
            "--brief", self.brief_path, "--skip-triage", "--skip-repro", "--max-rounds", "1",
            "--no-keep-worktree",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(rev_always_fix), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_nk, "--json",
        )
        self.assertEqual(code_nk, 1, err_nk)
        st_nk = json.loads(out_nk)["state"]
        self.assertEqual(st_nk["phase"], "escalated")
        self.assertIsNone(st_nk["worktree_path"])
        self.assertFalse(os.path.exists(wt_nk))


if __name__ == "__main__":
    unittest.main()
