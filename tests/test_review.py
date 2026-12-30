"""Unit tests for `no-slop-pr review` using stub agent CLIs (no network, no real agents)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import shutil
import stat
import sys
import tempfile
import unittest
from typing import Any
from unittest import mock

from tests.helpers import TempGitRepo

from no_slop_pr.cli import main
from no_slop_pr.review import AUTHOR_MODEL_NOTE, GEMINI_INSTRUCTION, REVIEW_PROMPT, parse_agent_output

DIFF_MARKER = "(v or '').strip()"


def _verdict(**overrides: Any) -> str:
    data: dict[str, Any] = {
        "verdict": "SHIP", "reviewer_model": "gemini-2.5-pro", "summary": "Minimal reachable fix.",
        "niche_preconditions": [], "failure_mode_hits": [], "findings": [],
        "evidence_refs": ["tests/test_svc.py::test_p (fails on main, passes on branch)"],
    }
    data.update(overrides)
    return json.dumps(data)


class TestReview(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = TempGitRepo()
        self.addCleanup(self.repo.__exit__)
        self.repo.write("src/svc.py", "def parse(v): return v.strip()\n")
        self.repo.write("tests/test_svc.py", "def test_p():\n    assert parse(' a ') == 'a'\n")
        self.repo.commit("chore: init")
        self.repo.checkout_new("fix/empty")
        self.repo.write("src/svc.py", "def parse(v): return (v or '').strip()\n")
        self.repo.write("tests/test_svc.py", "def test_p():\n    assert parse(' a ') == 'a'\n    assert parse(None) == ''\n")
        self.sha = self.repo.commit("fix: handle None")
        tmp = tempfile.TemporaryDirectory(prefix="no-slop-pr-bin-")
        self.addCleanup(tmp.cleanup)
        self.bin = tmp.name
        os.symlink(shutil.which("git") or "git", os.path.join(self.bin, "git"))
        env = mock.patch.dict(os.environ, {"PATH": self.bin})
        env.start()
        self.addCleanup(env.stop)

    def stub(self, name: str, stdout: str, *, code: int = 0, pre: str = "") -> str:
        path, log = os.path.join(self.bin, name), os.path.join(self.bin, f"{name}.log")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                f"#!{sys.executable}\nimport json, sys\n{pre}data = sys.stdin.read()\n"
                f"with open({log!r}, 'w') as fh:\n    json.dump({{'argv': sys.argv[1:], 'stdin': data}}, fh)\n"
                f"sys.stderr.write('stub stderr\\n')\nsys.stdout.write({stdout!r})\nsys.exit({code})\n"
            )
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        return path

    def log(self, name: str) -> dict[str, Any] | None:
        path = os.path.join(self.bin, f"{name}.log")
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

    def review(self, *extra: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["review", "--repo", self.repo.root, "--base", "main", "--profile", "oss-pr", *extra])
        return code, out.getvalue(), err.getvalue()

    def review_json(self, *extra: str) -> tuple[int, dict[str, Any]]:
        code, out, err = self.review("--json", *extra)
        self.assertIn(code, (0, 1), err)
        data = json.loads(out)
        self.addCleanup(lambda: os.path.exists(data["receipt_path"]) and os.remove(data["receipt_path"]))
        return code, data

    def test_ship_happy_path_writes_receipt_outside_repo(self) -> None:
        self.stub("gemini", _verdict())
        code, data = self.review_json("--author-model", "claude-opus-5")
        self.assertEqual(code, 0, data["verify"]["findings"])
        self.assertTrue(data["passed"])
        path = os.path.realpath(data["receipt_path"])
        self.assertNotEqual(os.path.commonpath([self.repo.root, path]), self.repo.root)
        with open(path, encoding="utf-8") as fh:
            receipt = json.load(fh)
        self.assertEqual((receipt["head_sha"], receipt["verdict"], receipt["review_source"], receipt["adapter"]), (self.sha, "SHIP", "cli", "gemini"))
        self.assertEqual(receipt["author_model"], "claude-opus-5")
        call = self.log("gemini")
        self.assertEqual(call["argv"], ["-p", GEMINI_INSTRUCTION])
        self.assertIn(DIFF_MARKER, call["stdin"])
        self.assertTrue(call["stdin"].startswith(REVIEW_PROMPT))
        self.assertNotIn(DIFF_MARKER, " ".join(call["argv"]))
        self.assertIn("trust_note", data)

    def test_fix_first_maps_to_fix_and_exits_1(self) -> None:
        finding = {"file": "src/svc.py", "reason": "extra helper", "fix": "inline it"}
        self.stub("gemini", _verdict(verdict="FIX_FIRST", failure_mode_hits=["over_engineered_fix"], findings=[finding]))
        out_path = os.path.join(self.repo.external_dir, "r.json")
        code, out, err = self.review("--agent", "gemini", "--out", out_path, "--author-model", "gpt-5")
        self.assertEqual(code, 1, err)
        self.assertIn("src/svc.py: extra helper -> inline it", out)
        self.assertIn("VERDICT_FIX", out)
        self.assertIn("not cryptographically attested", out)
        with open(out_path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["verdict"], "FIX")

    def test_fenced_json_output_is_parsed(self) -> None:
        self.stub("gemini", f"Review done.\n```json\n{_verdict()}\n```\nThanks.\n")
        code, data = self.review_json("--author-model", "claude-opus-5")
        self.assertEqual(code, 0, data["verify"]["findings"])
        self.assertEqual(data["review"]["adapter"], "gemini")

    def test_bad_agent_output_and_failures_exit_2(self) -> None:
        bad = {
            "malformed": ("{verdict: SHIP", 0, "not valid JSON"),
            "empty": ("  \n", 0, "empty output"),
            "missing": (json.dumps({"verdict": "SHIP"}), 0, "missing required field(s): reviewer_model"),
            "verdict": (_verdict(verdict="LGTM"), 0, "verdict must be one of"),
            "verdict_list": (_verdict(verdict=["SHIP"]), 0, "verdict must be one of"),
            "verdict_dict": (_verdict(verdict={"a": 1}), 0, "verdict must be one of"),
            "types": (_verdict(evidence_refs="x"), 0, "'evidence_refs' must be a list of strings"),
            "finding": (_verdict(findings=[{"file": "a.py", "reason": 1, "fix": "x"}]), 0, "findings[0]"),
            "array": ("[1, 2]", 0, "must be an object"),
            "nonzero": (_verdict(), 3, "exited with code 3: stub stderr"),
        }
        for case, (stdout, rc, expected) in bad.items():
            with self.subTest(case=case):
                self.stub("gemini", stdout, code=rc)
                code, _, err = self.review("--agent", "gemini", "--skip-check")
                self.assertEqual(code, 2)
                self.assertIn(expected, err)

    def test_timeout_kills_agent_and_exits_2(self) -> None:
        self.stub("gemini", _verdict(), pre="import time\ntime.sleep(30)\n")
        code, _, err = self.review("--agent", "gemini", "--timeout", "1")
        self.assertEqual(code, 2)
        self.assertIn("timed out after 1s", err)

    def test_missing_cli_exits_2(self) -> None:
        for argv, expected in ((("--agent", "auto"), "No agent CLI found"), (("--agent", "claude"), "'claude' not found"),
                               (("--agent", "custom", "--cmd", "no-such-agent-cli --x"), "not found"), (("--agent", "custom"), "requires a non-empty --cmd")):
            with self.subTest(argv=argv):
                code, _, err = self.review(*argv)
                self.assertEqual(code, 2)
                self.assertIn(expected, err)

    def test_print_prompt_never_calls_agent(self) -> None:
        self.stub("claude", _verdict())
        code, out, err = self.review("--print-prompt")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith(REVIEW_PROMPT))
        self.assertIn(f"head_ref: fix/empty ({self.sha})", out)
        self.assertIn("- src/svc.py (+1/-1)", out)
        self.assertIn("- fix: handle None", out)
        self.assertIn(DIFF_MARKER, out)
        self.assertIsNone(self.log("claude"))

    def test_out_inside_repo_and_dirty_worktree_exit_2(self) -> None:
        self.stub("claude", _verdict())
        code, _, err = self.review("--out", os.path.join(self.repo.root, "receipt.json"))
        self.assertEqual((code, "outside the repository" in err), (2, True))
        self.repo.write("src/svc.py", "def parse(v): return v\n")
        for extra in ((), ("--print-prompt",)):
            code, _, err = self.review(*extra)
            self.assertEqual((code, "dirty tracked files" in err), (2, True))
        self.assertIsNone(self.log("claude"))

    def test_auto_prefers_different_family_and_same_family_fails_verify(self) -> None:
        self.stub("claude", _verdict(reviewer_model="claude-sonnet-5"))
        self.stub("gemini", _verdict())
        code, data = self.review_json("--author-model", "claude-opus-5")
        self.assertEqual((code, data["review"]["adapter"]), (0, "gemini"))
        self.assertIsNone(self.log("claude"))

        os.remove(os.path.join(self.bin, "gemini"))
        code, data = self.review_json("--author-model", "claude-opus-5")
        self.assertEqual((code, data["review"]["adapter"]), (1, "claude"))
        self.assertIn("SAME_REVIEWER_MODEL_FAMILY", {f["code"] for f in data["verify"]["findings"]})

    def test_custom_cmd_and_adapter_argv(self) -> None:
        script = self.stub("my-agent", _verdict())
        cmd = f"{shlex.quote(script)} --flag 'two words'"
        code, data = self.review_json("--agent", "custom", "--cmd", cmd, "--model", "ignored", "--author-model", "claude-opus-5")
        self.assertEqual((code, data["review"]["adapter"]), (0, "custom"))
        call = self.log("my-agent")
        self.assertEqual(call["argv"], ["--flag", "two words"])
        self.assertIn(DIFF_MARKER, call["stdin"])

        self.stub("codex", _verdict(reviewer_model="gpt-5"))
        self.stub("claude", _verdict(reviewer_model="claude-sonnet-5"))
        claude_ro = ["-p", "--permission-mode", "plan", "--no-session-persistence", "--disallowedTools", "Edit,Write,NotebookEdit,Bash"]
        for agent, expected in (("codex", ["exec", "--sandbox", "read-only", "-m", "m1", "-"]), ("claude", [*claude_ro, "--model", "m1"])):
            with self.subTest(agent=agent):
                code, data = self.review_json("--agent", agent, "--model", "m1", "--author-model", "deepseek-v3", "--skip-check")
                self.assertEqual(code, 0, data["verify"]["findings"])
                self.assertEqual(self.log(agent)["argv"], expected)
                self.assertIn(DIFF_MARKER, self.log(agent)["stdin"])


    def test_bad_cmd_quoting_and_model_exit_2(self) -> None:
        self.stub("gemini", _verdict())
        cases = ((("--agent", "custom", "--cmd", "my-agent 'unclosed"), "Invalid --cmd quoting"),
                 (("--agent", "gemini", "--model=-x"), "Invalid --model"), (("--agent", "gemini", "--model", "  "), "Invalid --model"),
                 (("--agent", "gemini", "--model", "m1\n--yolo"), "Invalid --model"))
        for argv, expected in cases:
            with self.subTest(argv=argv):
                code, _, err = self.review(*argv)
                self.assertEqual(code, 2)
                self.assertIn(expected, err)
        self.assertIsNone(self.log("gemini"))

    def test_agent_writes_during_review_exit_2(self) -> None:
        cases = (("HEAD", f"open({os.path.join(self.repo.root, 'src', 'new.py')!r}, 'w').write('x')\n", "?? src/new.py"),
                 ("@", f"open({os.path.join(self.repo.root, 'src', 'svc.py')!r}, 'a').write('# x')\n", "src/svc.py"),
                 ("@", f"open({os.path.join(self.repo.root, 'src', 'new.py')!r}, 'a').write('y')\n", "?? src/new.py"))  # already untracked
        for head, pre, expected in cases:
            with self.subTest(head=head):
                self.stub("gemini", _verdict(), pre=pre)
                code, out, err = self.review("--agent", "gemini", "--head", head, "--skip-check", "--author-model", "gpt-5")
                self.assertEqual((code, out), (2, ""))
                self.assertIn("Agent modified or created files", err)
                self.assertIn(expected, err)
                self.repo.git("checkout", "--", "src/svc.py")

    def test_agent_edit_to_untracked_file_with_quoted_name_exit_2(self) -> None:
        path = self.repo.write('notes/my "draft" file.txt', "v1\n")  # git status quotes this name without -z
        self.stub("gemini", _verdict(), pre=f"open({path!r}, 'a').write('v2')\n")
        code, out, err = self.review("--agent", "gemini", "--skip-check", "--author-model", "gpt-5")
        self.assertEqual((code, out), (2, ""))
        self.assertIn('notes/my "draft" file.txt', err)

    def test_receipt_location_checked_before_agent_runs(self) -> None:
        self.stub("gemini", _verdict())
        with mock.patch.object(tempfile, "tempdir", self.repo.root):
            code, _, err = self.review("--agent", "gemini")
        self.assertEqual((code, "pass --out" in err), (2, True))
        code, _, err = self.review("--agent", "gemini", "--out", os.path.join(self.repo.external_dir, "missing", "r.json"))
        self.assertEqual((code, "parent directory does not exist" in err), (2, True))
        self.assertIsNone(self.log("gemini"))

    def test_parse_crlf_fence_and_trailing_snippet_fence(self) -> None:
        crlf = f"Checked {{edge}} cases.\r\n```json\r\n{_verdict()}\r\n```\r\n"
        two = f"Verdict:\n```json\n{_verdict(verdict='DROP')}\n```\nA finding looks like:\n```json\n{{\"file\": \"a.py\"}}\n```\n"
        self.assertEqual(parse_agent_output(crlf)["verdict"], "SHIP")
        self.assertEqual(parse_agent_output(two)["verdict"], "DROP")

    def test_json_output_notes_missing_author_model(self) -> None:
        self.stub("gemini", _verdict())
        _, data = self.review_json("--agent", "gemini", "--skip-check")
        self.assertEqual(data["notes"], [AUTHOR_MODEL_NOTE])
        _, data = self.review_json("--agent", "gemini", "--skip-check", "--author-model", "claude-opus-5")
        self.assertEqual(data["notes"], [])


if __name__ == "__main__":
    unittest.main()
