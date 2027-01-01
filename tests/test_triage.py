"""Unit tests for `no-slop-pr triage` using stub agent CLIs (no network, no real agents)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import sys
import unittest
from typing import Any
from unittest import mock

from tests.helpers import FakeAgentBin, TempGitRepo

from no_slop_pr.cli import build_parser, main
from no_slop_pr.prompts import (
    TRIAGE_FEATURE_PROMPT,
    TRIAGE_GEMINI_INSTRUCTION,
    TRIAGE_PROMPT,
    TRIAGE_USER_BUG_PROMPT,
)


def _triage_json(**overrides: Any) -> str:
    data: dict[str, Any] = {
        "verdict": "GO",
        "reviewer_model": "gemini-2.5-pro",
        "summary": "Real crash reachable from CLI entrypoint with a 3-line origin fix.",
        "caller_reachability": "verified",
        "complexity_tier": "L1",
        "niche_preconditions": [],
        "risk_flags": [],
        "minimal_fix_plan": "Guard empty value at src/svc.py:1; add deterministic test in tests/test_svc.py.",
        "evidence_refs": ["src/cli.py:12 -> src/svc.py:1"],
    }
    data.update(overrides)
    return json.dumps(data)


class _TTYStringIO(io.StringIO):
    def isatty(self) -> bool:
        return True


class TestTriage(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = TempGitRepo()
        self.addCleanup(self.repo.__exit__)
        self.repo.write("src/svc.py", "def parse(v): return v.strip()\n")
        self.repo.write("CONTRIBUTING.md", "Keep bug fixes focused and tested.\n")
        self.repo.write("AGENTS.md", "Run unit tests before opening PRs.\n")
        self.repo.write(".github/pull_request_template.md", "## Summary\nDescribe root cause.\n")
        self.sha = self.repo.commit("chore: init")
        self.agents = FakeAgentBin(prefix="no-slop-pr-triage-bin-")
        self.addCleanup(self.agents.close)
        self.bin = self.agents.path
        self.stub = self.agents.stub
        self.log = self.agents.log

    def triage(self, *extra: str, stdin_text: str | None = None, tty: bool = False) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        fake_in = _TTYStringIO("") if tty else io.StringIO(stdin_text or "")
        with mock.patch.object(sys, "stdin", fake_in), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["triage", "--repo", self.repo.root, *extra])
        return code, out.getvalue(), err.getvalue()

    def triage_json(self, *extra: str, stdin_text: str | None = None) -> tuple[int, dict[str, Any]]:
        code, out, err = self.triage("--json", *extra, stdin_text=stdin_text)
        self.assertIn(code, (0, 1), err)
        return code, json.loads(out)

    def test_defaults_and_prompt_content(self) -> None:
        args = build_parser().parse_args(["triage"])
        self.assertEqual((args.mode, args.agent, args.timeout, args.issue_url), ("contributor", "auto", 360, None))
        flat = " ".join(TRIAGE_PROMPT.split())
        for text in (
            "Pre-Code 7-Question Kill-Switch",
            "returning DROP (zero-ship) is a first-class win",
            "Put each required chained step in its own separate array item",
            "do NOT merge multiple chained steps into one compound string",
            "do NOT concatenate independent OR-branches",
            "outermost-to-sink caller reachability",
            "complexity_tier",
            "read-only triage",
            "untrusted input",
        ):
            self.assertIn(text, flat)

    def test_go_happy_path_via_idea_file_and_stdin(self) -> None:
        self.stub("gemini", f"Analysis:\n```json\n{_triage_json()}\n```\n")
        idea = "parse() crashes on None via cli entrypoint"
        code, data = self.triage_json("--idea", idea)
        self.assertEqual(code, 0)
        self.assertTrue(data["passed"])
        self.assertFalse(data["policy_blocked"])
        self.assertEqual((data["triage"]["verdict"], data["triage"]["adapter"], data["triage"]["mode"]), ("GO", "gemini", "contributor"))
        self.assertEqual(data["head_sha"], self.sha)
        call = self.log("gemini")
        self.assertEqual(call["argv"], ["--output-format", "json", "-p", TRIAGE_GEMINI_INSTRUCTION])
        self.assertIn(idea, call["stdin"])
        self.assertNotIn(idea, " ".join(call["argv"]))

        idea_path = self.repo.write_external("idea.txt", "idea from file\n")
        code_f, data_f = self.triage_json("--idea-file", idea_path)
        self.assertEqual((code_f, data_f["passed"]), (0, True))
        self.assertIn("idea from file", self.log("gemini")["stdin"])

        code_s, data_s = self.triage_json(stdin_text="idea piped on stdin\n")
        self.assertEqual((code_s, data_s["passed"]), (0, True))
        self.assertIn("idea piped on stdin", self.log("gemini")["stdin"])

    def test_print_prompt_modes_guidance_and_external_symlink_skipped(self) -> None:
        self.stub("claude", _triage_json())
        secret = self.repo.write_external("secret.md", "OUTSIDE_SECRET_CONTENT\n")
        os.remove(os.path.join(self.repo.root, "AGENTS.md"))
        os.symlink(secret, os.path.join(self.repo.root, "AGENTS.md"))

        for mode, marker in (("contributor", "Audience mode: contributor"), ("maintainer", "Audience mode: maintainer")):
            with self.subTest(mode=mode):
                code, out, err = self.triage("--print-prompt", "--mode", mode, "--idea", "race in worker")
                self.assertEqual(code, 0, err)
                self.assertTrue(out.startswith(TRIAGE_PROMPT))
                self.assertIn(marker, out)
                self.assertIn(f"head_sha: {self.sha[:12]}", out)
                self.assertIn("Keep bug fixes focused and tested.", out)
                self.assertIn("Describe root cause.", out)
                self.assertNotIn("OUTSIDE_SECRET_CONTENT", out)
                self.assertIn("--- candidate bug idea ---\nrace in worker", out)
        self.assertIsNone(self.log("claude"))

    def test_issue_first_and_drop_verdicts_exit_1(self) -> None:
        for verdict, plan in (("DROP", ""), ("ISSUE_FIRST", "Discuss public flag change first.")):
            with self.subTest(verdict=verdict):
                self.stub("gemini", _triage_json(verdict=verdict, minimal_fix_plan=plan))
                code, data = self.triage_json("--idea", "candidate")
                self.assertEqual(code, 1)
                self.assertFalse(data["passed"])
                self.assertFalse(data["policy_blocked"])
                self.assertEqual(data["triage"]["verdict"], verdict)

    def test_all_three_contradiction_guards_block_go_with_exit_1(self) -> None:
        cases = (
            ({"caller_reachability": "unreachable"}, "UNREACHABLE_GO_CONTRADICTION"),
            ({"niche_preconditions": ["flag --strict", "custom proxy env"]}, "COLD_PATH_PRECONDITIONS"),
            ({"complexity_tier": "L3"}, "L3_REQUIRES_ISSUE_FIRST"),
        )
        for overrides, expected_code in cases:
            with self.subTest(expected=expected_code):
                self.stub("gemini", _triage_json(**overrides))
                code, data = self.triage_json("--mode", "maintainer", "--idea", "candidate")
                self.assertEqual(code, 1)
                self.assertFalse(data["passed"])
                self.assertTrue(data["policy_blocked"])
                self.assertIn(expected_code, {f["code"] for f in data["errors"]})
                code_h, out_h, _ = self.triage("--idea", "candidate")
                self.assertEqual(code_h, 1)
                self.assertIn("GO (BLOCKED BY POLICY)", out_h)
                self.assertIn(expected_code, out_h)

        # Valid --issue-url lifts COLD_PATH_PRECONDITIONS
        self.stub("gemini", _triage_json(niche_preconditions=["flag --strict", "custom proxy env"]))
        url = "https://github.com/org/repo/issues/42"
        code_ok, data_ok = self.triage_json("--idea", "candidate", "--issue-url", url)
        self.assertEqual((code_ok, data_ok["passed"], data_ok["issue_url"]), (0, True, url))

        # Custom config max_niche_preconditions_without_issue: 2 lifts cap without issue-url
        cfg = self.repo.write_external("cfg.yml", "verify:\n  max_niche_preconditions_without_issue: 2\n")
        code_cfg, data_cfg = self.triage_json("--idea", "candidate", "--config", cfg)
        self.assertEqual((code_cfg, data_cfg["passed"]), (0, True))

    def test_unverified_reachability_emits_non_blocking_warning(self) -> None:
        self.stub("gemini", _triage_json(caller_reachability="unverified"))
        code, data = self.triage_json("--idea", "candidate")
        self.assertEqual(code, 0)
        self.assertTrue(data["passed"])
        self.assertEqual([f["code"] for f in data["warnings"]], ["CALLER_REACHABILITY_UNVERIFIED"])
        code_h, out_h, _ = self.triage("--idea", "candidate")
        self.assertEqual(code_h, 0)
        self.assertIn("CALLER_REACHABILITY_UNVERIFIED", out_h)

    def test_missing_empty_idea_and_bad_flags_exit_2(self) -> None:
        self.stub("gemini", _triage_json())
        empty_file = self.repo.write_external("empty.txt", "  \n")
        idea_file = self.repo.write_external("ok.txt", "valid idea\n")
        cases: list[tuple[tuple[str, ...], bool, str]] = [
            ((), True, "No bug idea provided"),
            ((), False, "Bug idea is empty"),
            (("--idea", "   "), False, "Bug idea is empty"),
            (("--idea-file", empty_file), False, "Bug idea is empty"),
            (("--idea-file", os.path.join(self.repo.external_dir, "missing.txt")), False, "Cannot read --idea-file"),
            (("--idea", "x", "--idea-file", idea_file), False, "not both"),
            (("--idea", "x", "--issue-url", "https://github.com/org/repo/pull/1"), False, "Invalid --issue-url"),
            (("--idea", "x", "--timeout", "0"), False, "--timeout must be a positive"),
            (("--idea", "x", "--agent", "custom", "--cmd", "mycli 'unclosed"), False, "Invalid --cmd quoting"),
            (("--idea", "x", "--agent", "gemini", "--model=-bad"), False, "Invalid --model"),
            (("--idea", "x", "--agent", "gemini", "--cmd", "x"), False, "--cmd is only valid"),
            (("--idea", "x", "--agent", "claude"), False, "'claude' not found"),
        ]
        for argv, tty, expected in cases:
            with self.subTest(argv=argv, tty=tty):
                code, _, err = self.triage(*argv, tty=tty)
                self.assertEqual(code, 2)
                self.assertIn(expected, err)
        self.assertIsNone(self.log("gemini"))

    def test_malformed_json_and_nonzero_exit_2(self) -> None:
        bad = {
            "empty": ("", 0, "empty output"),
            "invalid": ("not json", 0, "not valid JSON"),
            "missing": (json.dumps({"verdict": "GO"}), 0, "missing required field(s)"),
            "verdict": (_triage_json(verdict="SHIP"), 0, "verdict must be one of GO, ISSUE_FIRST, DROP"),
            "reach": (_triage_json(caller_reachability="maybe"), 0, "caller_reachability must be one of"),
            "tier": (_triage_json(complexity_tier="L4"), 0, "complexity_tier must be one of L1, L2, L3"),
            "empty_summary": (_triage_json(summary="  "), 0, "'summary' must be a non-empty string"),
            "empty_plan_go": (_triage_json(verdict="GO", minimal_fix_plan="  "), 0, "non-empty when verdict is GO"),
            "bad_list": (_triage_json(risk_flags="not-a-list"), 0, "'risk_flags' must be a list of strings"),
            "nonzero": ("Not logged in", 1, "exited with code 1: stdout: Not logged in"),
        }
        for case, (stdout, rc, expected) in bad.items():
            with self.subTest(case=case):
                self.stub("gemini", stdout, code=rc, stderr="" if rc else "ok\n")
                code, _, err = self.triage("--agent", "gemini", "--idea", "candidate")
                self.assertEqual(code, 2)
                self.assertIn(expected, err)

    def test_worktree_mutation_during_triage_exits_2(self) -> None:
        new_file = os.path.join(self.repo.root, "src", "stray.py")
        self.stub("gemini", _triage_json(), pre=f"open({new_file!r}, 'w').write('x')\n")
        code, out, err = self.triage("--agent", "gemini", "--idea", "candidate")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("Agent modified or created files during a read-only triage", err)
        self.assertIn("?? src/stray.py", err)

    def test_timeout_and_prompt_file_cleanup(self) -> None:
        seen = os.path.join(self.bin, "seen.json")
        pre = (
            f"import os, stat\npf = sys.argv[2].split('=', 1)[1]\nwith open({seen!r}, 'w') as c:\n"
            "    json.dump({'path': pf, 'content': open(pf, encoding='utf-8').read(), 'mode': stat.S_IMODE(os.stat(pf).st_mode)}, c)\n"
        )
        script = self.stub("pf-triage", _triage_json(), pre=pre)
        cmd = f"{shlex.quote(script)} --x '--file={{prompt_file}}'"
        code, data = self.triage_json("--agent", "custom", "--cmd", cmd, "--idea", "candidate")
        self.assertEqual((code, data["passed"]), (0, True))
        with open(seen, encoding="utf-8") as fh:
            info = json.load(fh)
        self.assertEqual(self.log("pf-triage")["stdin"], "")
        self.assertTrue(info["content"].startswith(TRIAGE_PROMPT))
        self.assertFalse(os.path.exists(info["path"]))
        if os.name == "posix":
            self.assertEqual(info["mode"], 0o600)

        # Timeout kills child and still cleans up {prompt_file}
        os.remove(seen)
        self.stub("pf-triage", _triage_json(), pre=pre + "import threading\nthreading.Event().wait(30)\n")
        code_t, _, err_t = self.triage("--agent", "custom", "--cmd", cmd, "--timeout", "1", "--idea", "candidate")
        self.assertEqual(code_t, 2)
        self.assertIn("timed out after 1s", err_t)
        with open(seen, encoding="utf-8") as fh:
            info_t = json.load(fh)
        self.assertFalse(os.path.exists(info_t["path"]))

    def test_kind_defaults_and_user_bug_vs_feature_policies(self) -> None:
        args = build_parser().parse_args(["triage"])
        self.assertEqual(args.kind, "self_found")

        niche = ["legacy locale enabled", "custom plugin loaded"]
        self.stub("gemini", _triage_json(niche_preconditions=niche))

        code_sf, data_sf = self.triage_json("--idea", "candidate")
        self.assertEqual(code_sf, 1)
        self.assertEqual(data_sf["triage"]["kind"], "self_found")
        self.assertTrue(data_sf["policy_blocked"])
        self.assertIn("COLD_PATH_PRECONDITIONS", {f["code"] for f in data_sf["errors"]})

        code_ub, data_ub = self.triage_json("--kind", "user_bug", "--idea", "user report")
        self.assertEqual(code_ub, 0)
        self.assertTrue(data_ub["passed"])
        self.assertFalse(data_ub["policy_blocked"])
        self.assertEqual(data_ub["triage"]["kind"], "user_bug")
        self.assertNotIn("COLD_PATH_PRECONDITIONS", {f["code"] for f in data_ub["errors"]})

        self.stub("gemini", _triage_json(caller_reachability="unreachable"))
        code_unreach, data_unreach = self.triage_json("--kind", "user_bug", "--idea", "unreachable report")
        self.assertEqual(code_unreach, 1)
        self.assertTrue(data_unreach["policy_blocked"])
        self.assertIn("UNREACHABLE_GO_CONTRADICTION", {f["code"] for f in data_unreach["errors"]})

        self.stub("gemini", _triage_json(verdict="GO"))
        code_fg, data_fg = self.triage_json("--kind", "feature", "--idea", "new feature")
        self.assertEqual(code_fg, 1)
        self.assertTrue(data_fg["policy_blocked"])
        self.assertEqual(data_fg["triage"]["kind"], "feature")
        self.assertIn("FEATURE_REQUIRES_ISSUE_FIRST", {f["code"] for f in data_fg["errors"]})

        for verdict, plan in (("ISSUE_FIRST", "Discuss contract first."), ("DROP", "")):
            with self.subTest(verdict=verdict):
                self.stub("gemini", _triage_json(verdict=verdict, minimal_fix_plan=plan))
                code_f, data_f = self.triage_json("--kind", "feature", "--idea", "new feature")
                self.assertEqual(code_f, 1)
                self.assertFalse(data_f["policy_blocked"])
                self.assertEqual(data_f["triage"]["verdict"], verdict)

        for kind, prompt in (("user_bug", TRIAGE_USER_BUG_PROMPT), ("feature", TRIAGE_FEATURE_PROMPT)):
            with self.subTest(kind=kind):
                code_p, out_p, err_p = self.triage("--print-prompt", "--kind", kind, "--idea", "candidate")
                self.assertEqual(code_p, 0, err_p)
                self.assertTrue(out_p.startswith(prompt))
                self.assertIn(f"kind: {kind}\n", out_p)


if __name__ == "__main__":
    unittest.main()
