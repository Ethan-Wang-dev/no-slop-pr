"""Unit tests for `no-slop-pr review` using stub agent CLIs (no network, no real agents)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import tempfile
import unittest
from typing import Any
from unittest import mock

from tests.helpers import FakeAgentBin, TempGitRepo

from no_slop_pr.cli import main
from no_slop_pr.commands.review import AUTHOR_MODEL_ERROR, MAX_PR_BODY_CHARS, WAIVER_NOTE, parse_agent_output
from no_slop_pr.prompts import GEMINI_INSTRUCTION, REVIEW_PROMPT

DIFF_MARKER = "(v or '').strip()"
AUTHOR = ("--author-model", "gpt-5")


def _verdict(**overrides: Any) -> str:
    data: dict[str, Any] = {
        "verdict": "SHIP", "reviewer_model": "gemini-2.5-pro", "summary": "Minimal reachable fix.", "caller_reachability": "verified",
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
        self.sha = self.repo.commit("fix: handle None\n\nCallers pass None when the optional field is absent.")
        self.agents = FakeAgentBin(prefix="no-slop-pr-bin-")
        self.addCleanup(self.agents.close)
        self.bin = self.agents.path
        self.stub = self.agents.stub
        self.log = self.agents.log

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
        self.assertEqual(call["argv"], ["--output-format", "json", "-p", GEMINI_INSTRUCTION])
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
            "nonzero": (_verdict(), 3, "exited with code 3: stderr: stub stderr | stdout: {"),
            "reach_missing": (json.dumps({k: v for k, v in json.loads(_verdict()).items() if k != "caller_reachability"}), 0, "missing required field(s): caller_reachability"),
            "reach_invalid": (_verdict(caller_reachability="probably"), 0, "caller_reachability must be one of verified, unverified, unreachable"),
            "reach_list": (_verdict(caller_reachability=["verified"]), 0, "caller_reachability must be one of"),
        }
        for case, (stdout, rc, expected) in bad.items():
            with self.subTest(case=case):
                self.stub("gemini", stdout, code=rc)
                code, _, err = self.review("--agent", "gemini", "--skip-check", *AUTHOR)
                self.assertEqual(code, 2)
                self.assertIn(expected, err)

    def test_timeout_kills_agent_and_exits_2(self) -> None:
        self.stub("gemini", _verdict(), pre="import time\ntime.sleep(30)\n")
        code, _, err = self.review("--agent", "gemini", "--timeout", "1", *AUTHOR)
        self.assertEqual(code, 2)
        self.assertIn("timed out after 1s", err)

    def test_missing_cli_exits_2(self) -> None:
        for argv, expected in ((("--agent", "auto"), "No agent CLI found"), (("--agent", "claude"), "'claude' not found"),
                               (("--agent", "custom", "--cmd", "no-such-agent-cli --x"), "not found"), (("--agent", "custom"), "requires a non-empty --cmd")):
            with self.subTest(argv=argv):
                code, _, err = self.review(*argv, *AUTHOR)
                self.assertEqual(code, 2)
                self.assertIn(expected, err)

    def test_print_prompt_never_calls_agent(self) -> None:
        self.stub("claude", _verdict())
        code, out, err = self.review("--print-prompt")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith(REVIEW_PROMPT))
        self.assertIn(f"head_ref: fix/empty ({self.sha})", out)
        self.assertIn("- src/svc.py (+1/-1)", out)
        self.assertIn("fix: handle None\n\nCallers pass None when the optional field is absent.", out)  # full body, not just the subject
        self.assertIn("linked_issue: (none provided)", out)
        self.assertIn(DIFF_MARKER, out)
        self.assertIsNone(self.log("claude"))

    def test_prompt_requires_preconditions_reachability_and_correctness(self) -> None:
        flat = " ".join(REVIEW_PROMPT.split())
        for text in ("Preconditions (always, even when leaning SHIP): pick the single narrowest bug",
                     "must ALL hold at the same time (AND-chained)",
                     "List each required chained condition as its own separate array item rather than collapsing multiple chained steps into one compound string.",
                     "Do not concatenate separate OR-scenarios",
                     "do not list ordinary runtime events (transient lock contention, network hiccups, normal restarts)",
                     "Caller reachability:", "never assume reachability", '"caller_reachability": "verified" or "unverified" or "unreachable"',
                     "break an existing working user setup", "not worth the complexity", "report them as correctness_bug",
                     "Do not rubber-stamp SHIP", "untrusted PR data", "read-only review", "can be read from disk"):
            self.assertIn(text, flat)
        self.assertLess(flat.index("Preconditions (always"), flat.index("Verdict rules:"))

    def test_pr_body_draft_alias_and_issue_url_in_change_block(self) -> None:
        body = self.repo.write_external("pr.md", "Fixes a crash reported by a user.\n\xff\n")
        url = "https://github.com/org/repo.js/issues/42"
        for flag in ("--pr-body", "--draft"):
            with self.subTest(flag=flag):
                code, out, err = self.review("--print-prompt", flag, body, "--issue-url", url)
                self.assertEqual(code, 0, err)
                change = out.split("=== BEGIN CHANGE ===", 1)[1]
                self.assertIn("--- PR description ---\nFixes a crash reported by a user.", change)
                self.assertIn(f"linked_issue: {url}", change)
        with open(body, "w", encoding="utf-8") as fh:
            fh.write("x" * (MAX_PR_BODY_CHARS + 50))
        code, out, _ = self.review("--print-prompt", "--pr-body", body)
        self.assertEqual(code, 0)
        self.assertIn("x" * MAX_PR_BODY_CHARS + f"\n[PR description truncated at {MAX_PR_BODY_CHARS} chars]", out)
        self.assertNotIn("x" * (MAX_PR_BODY_CHARS + 1), out)

    def test_invalid_issue_url_and_missing_pr_body_exit_2(self) -> None:
        self.stub("gemini", _verdict())
        bad_urls = ("https://github.com/org/repo/pull/1", "http://github.com/org/repo/issues/1", "https://github.com/org/repo/issues/1\n",
                    "https://github.com/org/repo/issues/1/x", "https://github.com/org/issues/1", "https://evil.com/org/repo/issues/1")
        for url in bad_urls:
            with self.subTest(url=url):
                code, _, err = self.review("--agent", "gemini", "--issue-url", url)
                self.assertEqual((code, "Invalid --issue-url" in err), (2, True))
        for path in (os.path.join(self.repo.external_dir, "missing.md"), self.repo.external_dir):
            with self.subTest(path=path):
                code, _, err = self.review("--agent", "gemini", "--print-prompt", "--pr-body", path)
                self.assertEqual((code, "Cannot read --pr-body" in err), (2, True))
        self.assertIsNone(self.log("gemini"))

    def test_bulky_diffs_omitted_but_listed_and_total_cap(self) -> None:
        line = "value = '" + "a" * 90 + "'\n"
        self.repo.write("assets/logo.svg", "<svg>SVG_BODY_MARKER</svg>\n")
        self.repo.write("web/package-lock.json", '{"lock": "LOCK_BODY_MARKER"}\n')
        self.repo.write_bytes("assets/icon.png", b"\x89PNG\x00\x01\x02")
        self.repo.write("gen/huge.py", "HUGE_BODY_MARKER = 1\n" + line * 250)
        for i in range(6):
            self.repo.write(f"src/part{i}.py", f"PART_{i}_MARKER = 1\n" + line * 150)
        self.repo.git("mv", "tests/test_svc.py", "tests/test svc renamed.py")
        self.repo.commit("feat: add assets and parts")
        code, out, err = self.review("--print-prompt")
        self.assertEqual(code, 0, err)
        for listed in ("- assets/logo.svg (+1/-0) (diff omitted: svg; read it from disk)", "- web/package-lock.json (+1/-0) (diff omitted: lockfile; read it from disk)",
                       "- assets/icon.png (binary) (diff omitted: binary; read it from disk)", "- gen/huge.py (+251/-0) (diff omitted: too large; read it from disk)",
                       "- src/part5.py (+151/-0) (diff omitted: total diff cap; read it from disk)", "- tests/test_svc.py -> tests/test svc renamed.py (+1/-0)\n"):
            self.assertIn(listed, out)
        for absent in ("SVG_BODY_MARKER", "LOCK_BODY_MARKER", "HUGE_BODY_MARKER", "PART_5_MARKER"):
            self.assertNotIn(absent, out)
        for present in ("PART_0_MARKER", "PART_4_MARKER", "rename to tests/test svc renamed.py", "+    assert parse(None) == ''", DIFF_MARKER):
            self.assertIn(present, out)
        self.assertIn("[diff omitted for 5 file(s); total diff cap of 80000 chars reached; read them from disk: ", out)
        self.assertLess(len(out.split("--- unified diff", 1)[1]), 80_000 + 2_000)

    def test_out_inside_repo_and_dirty_worktree_exit_2(self) -> None:
        self.stub("claude", _verdict())
        code, _, err = self.review("--out", os.path.join(self.repo.root, "receipt.json"), *AUTHOR)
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
        claude_ro = ["-p", "--output-format", "json", "--permission-mode", "plan", "--no-session-persistence", "--disallowedTools", "Edit,Write,NotebookEdit,Bash"]
        for agent, expected in (("codex", ["exec", "--json", "--sandbox", "read-only", "-m", "m1", "-"]), ("claude", [*claude_ro, "--model", "m1"])):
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
                code, _, err = self.review(*argv, *AUTHOR)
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
            code, _, err = self.review("--agent", "gemini", *AUTHOR)
        self.assertEqual((code, "pass --out" in err), (2, True))
        code, _, err = self.review("--agent", "gemini", "--out", os.path.join(self.repo.external_dir, "missing", "r.json"), *AUTHOR)
        self.assertEqual((code, "parent directory does not exist" in err), (2, True))
        self.assertIsNone(self.log("gemini"))

    def test_parse_crlf_fence_and_trailing_snippet_fence(self) -> None:
        crlf = f"Checked {{edge}} cases.\r\n```json\r\n{_verdict()}\r\n```\r\n"
        two = f"Verdict:\n```json\n{_verdict(verdict='DROP')}\n```\nA finding looks like:\n```json\n{{\"file\": \"a.py\"}}\n```\n"
        self.assertEqual(parse_agent_output(crlf)["verdict"], "SHIP")
        self.assertEqual(parse_agent_output(two)["verdict"], "DROP")

    def test_missing_author_model_fails_preflight_unless_waived(self) -> None:
        self.stub("gemini", _verdict())
        for extra in ((), ("--author-model", ""), ("--author-model", "Unknown"), ("--author-model", " n/a ")):
            with self.subTest(extra=extra):
                code, out, err = self.review("--agent", "gemini", "--skip-check", *extra)
                self.assertEqual((code, out), (2, ""))
                self.assertIn(AUTHOR_MODEL_ERROR, err)
        self.assertIsNone(self.log("gemini"))
        self.assertTrue(all(flag in AUTHOR_MODEL_ERROR for flag in ("--author-model", "--allow-unspecified-author")))

        cfg = self.repo.write_external("off.yml", "verify:\n  require_distinct_reviewer_model: false\n")
        code, data = self.review_json("--agent", "gemini", "--skip-check", "--config", cfg)  # policy off: no pre-flight error, no note
        self.assertEqual((code, data["notes"]), (0, []))
        with open(data["receipt_path"], encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["author_model"], "unspecified")

        code, data = self.review_json("--agent", "gemini", "--skip-check", "--allow-unspecified-author")
        self.assertEqual((code, data["passed"], data["notes"]), (0, True, [WAIVER_NOTE]))
        self.assertIn("waived", WAIVER_NOTE)
        code, out, err = self.review("--agent", "gemini", "--allow-unspecified-author", "--out", os.path.join(self.repo.external_dir, "w.json"))
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"note: {WAIVER_NOTE}", out)
        self.assertIn("caller_reachability: verified", out)
        _, data = self.review_json("--agent", "gemini", "--skip-check", "--author-model", "claude-opus-5", "--allow-unspecified-author")
        self.assertEqual(data["notes"], [])  # waiver is a no-op when a real author model is given

    def test_issue_url_and_author_recorded_and_lift_cold_path_cap(self) -> None:
        url, two_niche = "https://github.com/org/repo.js/issues/42", ["flag --strict", "remote proxy"]
        self.stub("gemini", _verdict(niche_preconditions=two_niche))
        def run(*extra: str) -> tuple[int, dict[str, Any], dict[str, Any]]:
            code, data = self.review_json("--agent", "gemini", "--author-model", "claude-opus-5", *extra)
            with open(data["receipt_path"], encoding="utf-8") as fh:
                return code, data, json.load(fh)
        code, data, receipt = run("--issue-url", url, "--issue-author", "ext-user")
        self.assertEqual(code, 0, data["verify"]["findings"])
        self.assertEqual({k: receipt[k] for k in ("existing_issue_url", "repo", "existing_issue_author", "caller_reachability", "niche_preconditions")},
                         {"existing_issue_url": url, "repo": "org/repo.js", "existing_issue_author": "ext-user", "caller_reachability": "verified", "niche_preconditions": two_niche})
        for extra in (("--issue-url", url), ()):
            with self.subTest(extra=extra):
                code, data, receipt = run(*extra)
                self.assertEqual(code, 1)
                self.assertIn("COLD_PATH_PRECONDITIONS", {f["code"] for f in data["verify"]["findings"]})
                self.assertEqual(receipt.get("existing_issue_author"), "" if extra else None)

    def test_invalid_issue_author_or_author_without_url_exit_2(self) -> None:
        self.stub("gemini", _verdict())
        url = "https://github.com/org/repo/issues/1"
        for login in ("-bob", "bob-", "a--b", "x" * 40, "bob smith", "bob\n", "@bob", "bob_x", ""):
            with self.subTest(login=login):
                code, _, err = self.review("--agent", "gemini", *AUTHOR, "--issue-url", url, f"--issue-author={login}")
                self.assertEqual((code, "Invalid --issue-author" in err), (2, True))
        code, _, err = self.review("--agent", "gemini", *AUTHOR, "--issue-author", "bob")
        self.assertEqual((code, "--issue-author requires --issue-url" in err), (2, True))
        self.assertIsNone(self.log("gemini"))
        code, _, err = self.review("--print-prompt", "--issue-url", url, "--issue-author", "a-b" + "c" * 36)
        self.assertEqual(code, 0, err)

    def test_ship_contradicting_reachability_or_bug_fails_verify(self) -> None:
        cases = (({"caller_reachability": "unreachable"}, "UNREACHABLE_SHIP_CONTRADICTION"), ({"failure_mode_hits": ["correctness_bug"]}, "BUG_HIT_SHIP_CONTRADICTION"))
        for overrides, expected in cases:
            with self.subTest(expected=expected):
                self.stub("gemini", _verdict(**overrides))
                code, data = self.review_json("--agent", "gemini", "--skip-check", *AUTHOR)
                self.assertEqual(code, 1)
                self.assertIn(expected, {f["code"] for f in data["verify"]["findings"]})
        self.stub("gemini", _verdict(caller_reachability="unverified"))
        code, data = self.review_json("--agent", "gemini", "--skip-check", *AUTHOR)
        self.assertEqual((code, [f["code"] for f in data["verify"]["findings"]]), (0, ["CALLER_REACHABILITY_UNVERIFIED"]))

    def test_diff_order_prod_test_doc_so_docs_do_not_evict_tests(self) -> None:
        line = "value = '" + "a" * 90 + "'\n"
        self.repo.write("README.md", "README_MARKER\n" + line * 180)
        for i in range(4):
            self.repo.write(f"docs/guide{i}.md", f"GUIDE_{i}_MARKER\n" + line * 180)
        self.repo.write("tests/test_big.py", "TEST_BIG_MARKER = 1\n" + line * 100)
        self.repo.commit("docs: add guides and a test")
        code, out, err = self.review("--print-prompt")
        self.assertEqual(code, 0, err)
        for present in ("TEST_BIG_MARKER", "+    assert parse(None) == ''", DIFF_MARKER, "README_MARKER", "GUIDE_1_MARKER"):
            self.assertIn(present, out)
        self.assertNotIn("GUIDE_3_MARKER", out)
        self.assertIn("- docs/guide3.md (+181/-0) (diff omitted: total diff cap; read it from disk)", out)
        listing = out.split("changed_files:", 1)[1].split("\n\n", 1)[0]
        order = [listing.index(f"- {p} ") for p in ("src/svc.py", "tests/test_big.py", "tests/test_svc.py", "README.md", "docs/guide0.md")]
        self.assertEqual(order, sorted(order))

    def test_nonzero_exit_shows_stdout_when_stderr_is_empty_or_short(self) -> None:
        cases = (("", "stdout: Not logged in · Please run /login"), ("warn: x\n", "stderr: warn: x | stdout: Not logged in"))
        for stderr, expected in cases:
            with self.subTest(stderr=stderr):
                self.stub("gemini", "Not logged in · Please run /login\n", code=1, stderr=stderr)
                code, _, err = self.review("--agent", "gemini", "--skip-check", "--author-model", "gpt-5")
                self.assertEqual(code, 2)
                self.assertIn(f"exited with code 1: {expected}", err)
        self.stub("gemini", "Not logged in\n", code=1, stderr="E" * 300 + "\n")
        _, _, err = self.review("--agent", "gemini", "--skip-check", *AUTHOR)
        self.assertIn("stderr: EEE", err)
        self.assertNotIn("stdout:", err)
        self.stub("gemini", "", code=4, stderr="")
        self.assertIn("exited with code 4: (no output)", self.review("--agent", "gemini", "--skip-check", *AUTHOR)[2])

    def test_custom_prompt_file_placeholder_is_replaced_and_deleted(self) -> None:
        seen = os.path.join(self.bin, "seen.json")
        pre = (f"import os, stat\npf = sys.argv[2].split('=', 1)[1]\nwith open({seen!r}, 'w') as c:\n"
               "    json.dump({'path': pf, 'content': open(pf, encoding='utf-8').read(), 'mode': stat.S_IMODE(os.stat(pf).st_mode)}, c)\n")
        def run(code: int, *extra: str) -> tuple[int, str, dict[str, Any]]:
            os.path.exists(seen) and os.remove(seen)
            script = self.stub("pf-agent", _verdict(), code=code, pre=pre)
            rc, _, err = self.review("--agent", "custom", "--cmd", f"{shlex.quote(script)} --x '--file={{prompt_file}}'", "--author-model", "claude-opus-5",
                                     "--skip-check", "--out", os.path.join(self.repo.external_dir, "pf.json"), *extra)
            with open(seen, encoding="utf-8") as fh:
                return rc, err, json.load(fh)
        rc, err, info = run(0)
        self.assertEqual(rc, 0, err)
        call = self.log("pf-agent")
        self.assertEqual(call["argv"], ["--x", f"--file={info['path']}"])
        self.assertEqual(call["stdin"], "")  # prompt goes only to the file, never twice
        self.assertTrue(info["content"].startswith(REVIEW_PROMPT))
        self.assertNotEqual(os.path.commonpath([self.repo.root, os.path.realpath(info["path"])]), self.repo.root)
        self.assertFalse(os.path.exists(info["path"]))
        if os.name == "posix":
            self.assertEqual(info["mode"], 0o600)
        rc, err, info = run(5)
        self.assertEqual((rc, "exited with code 5" in err), (2, True))
        self.assertFalse(os.path.exists(info["path"]))
        pre += "import time\ntime.sleep(30)\n"
        rc, err, info = run(0, "--timeout", "1")
        self.assertEqual((rc, "timed out" in err), (2, True))
        self.assertFalse(os.path.exists(info["path"]))

        with mock.patch.object(tempfile, "tempdir", self.repo.root):
            code, _, err = self.review("--agent", "custom", "--cmd", "pf-agent {prompt_file}", "--author-model", "gpt-5",
                                       "--out", os.path.join(self.repo.external_dir, "pf2.json"))
        self.assertEqual((code, "to use {prompt_file}" in err), (2, True))

    def test_angle_a_nit_vs_blocker_layering_and_fail_closed_severity(self) -> None:
        # nit-only FIX_FIRST with clean failure_mode_hits & verified reachability -> advisory SHIP (exit 0)
        nit_finding = {"file": "src/svc.py", "reason": "minor variable name", "fix": "rename v to raw", "severity": "nit"}
        self.stub("gemini", _verdict(verdict="FIX_FIRST", findings=[nit_finding]))
        code, out, err = self.review("--agent", "gemini", "--skip-check", "--author-model", "claude-opus-5")
        self.assertEqual(code, 0, out + err)
        self.assertIn("no-slop-pr review: SHIP", out)
        self.assertIn("[nit] src/svc.py: minor variable name -> rename v to raw", out)
        self.assertIn("nit finding(s) are advisory", out)

        # Missing severity defaults to blocker -> keeps FIX_FIRST (exit 1)
        legacy_finding = {"file": "src/svc.py", "reason": "extra helper", "fix": "inline it"}
        self.stub("gemini", _verdict(verdict="FIX_FIRST", findings=[legacy_finding]))
        code_leg, data_leg = self.review_json("--agent", "gemini", "--skip-check", "--author-model", "claude-opus-5")
        self.assertEqual(code_leg, 1)
        self.assertEqual(data_leg["review"]["verdict"], "FIX_FIRST")
        self.assertNotIn("severity", data_leg["review"]["findings"][0])

        # Mixed nit + blocker keeps FIX_FIRST (exit 1)
        blocker = {"file": "src/svc.py", "reason": "crashes on empty", "fix": "guard", "severity": "blocker"}
        self.stub("gemini", _verdict(verdict="FIX_FIRST", findings=[nit_finding, blocker]))
        code_mix, data_mix = self.review_json("--agent", "gemini", "--skip-check", "--author-model", "claude-opus-5")
        self.assertEqual(code_mix, 1)
        self.assertEqual(data_mix["review"]["verdict"], "FIX_FIRST")

        # Never downgrade FIX_FIRST when failure_mode_hits non-empty, unreachable, or empty findings; never downgrade DROP
        for label, overrides in (
            ("hits", {"verdict": "FIX_FIRST", "findings": [nit_finding], "failure_mode_hits": ["low_impact_churn"]}),
            ("unreachable", {"verdict": "FIX_FIRST", "findings": [nit_finding], "caller_reachability": "unreachable"}),
            ("empty_findings", {"verdict": "FIX_FIRST", "findings": []}),
            ("drop_verdict", {"verdict": "DROP", "findings": [nit_finding]}),
        ):
            with self.subTest(label=label):
                self.stub("gemini", _verdict(**overrides))
                code_keep, data_keep = self.review_json("--agent", "gemini", "--skip-check", "--author-model", "claude-opus-5")
                self.assertEqual(code_keep, 1)
                self.assertEqual(data_keep["review"]["verdict"], overrides["verdict"])

        # Misplaced REV-* entry dropped fails closed (keeps FIX_FIRST)
        misplaced = {"file": "REV-MECHANISM", "reason": "duplicate", "fix": "remove"}
        self.stub("gemini", _verdict(verdict="FIX_FIRST", findings=[nit_finding, misplaced]))
        code_mp, data_mp = self.review_json("--agent", "gemini", "--skip-check", "--author-model", "claude-opus-5")
        self.assertEqual(code_mp, 1)
        self.assertEqual(data_mp["review"]["verdict"], "FIX_FIRST")

        # Invalid severity fails closed with exit 2
        for bad_sev in ("warn", 123, None, True, ""):
            with self.subTest(bad_sev=bad_sev):
                self.stub("gemini", _verdict(findings=[{**nit_finding, "severity": bad_sev}]))
                code_bad, _, err_bad = self.review("--agent", "gemini", "--skip-check", "--author-model", "claude-opus-5")
                self.assertEqual(code_bad, 2)
                self.assertIn("severity", err_bad)

    def test_parse_angle_b_output_ignores_spoofed_score_total_and_accepts_nits(self) -> None:
        from no_slop_pr.commands.review import parse_angle_b_output

        raw = json.dumps({
            "verdict": "APPROVE",
            "scores": {"signal": 18, "scope_correctness": 16, "verification": 18, "risk_honesty": 10, "readability": 10},
            "score_total": 99,
            "vetoes": [],
            "blocking_issues": [],
            "subtraction_suggestions": [],
            "nits": ["Consider shortening comment"],
            "summary": "Looks reasonable.",
        })
        parsed = parse_angle_b_output(raw)
        self.assertEqual(parsed["score_total"], 72)
        self.assertEqual(parsed["effective_max"], 100)
        self.assertEqual(parsed["nits"], ["Consider shortening comment"])

        # Missing scores fails closed (no legacy score_total fallback)
        legacy = json.dumps({
            "verdict": "APPROVE",
            "score_total": 95,
            "vetoes": [],
            "blocking_issues": [],
            "subtraction_suggestions": [],
            "summary": "Legacy.",
        })
        with self.assertRaises(Exception):
            parse_angle_b_output(legacy)

if __name__ == "__main__":
    unittest.main()
