"""Tests for AI policy evaluation (`CHK-AI-POLICY`) and its CLI/run wiring."""

from __future__ import annotations

import json
import os
import re
import string
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tests.helpers  # noqa: F401 - ensures src/ is on sys.path

from no_slop_pr import prompts
from no_slop_pr.checks import ai_policy as ap
from no_slop_pr.commands import run as run_command
from no_slop_pr.config import AiPolicyConfig, build_config
from no_slop_pr.git_ops import get_commit_trailers, list_files_at_ref
from no_slop_pr.models import AttemptRecord, CheckResult, DiffMetrics, RunState, TaskBrief
from no_slop_pr.pipeline import runner
from no_slop_pr.pipeline.state import save_state

SRC = Path(__file__).resolve().parents[1] / "src"
MARKER = "AI Assistance Disclosure"
AI_TRAILER = "Co-Authored-By: Claude <noreply@anthropic.com>"
AI_MESSAGE = f"Fix greeting\n\nBody text.\n\n{AI_TRAILER}\n"
FOOTER = "🤖 Generated with [Claude Code](https://claude.com/claude-code)"
BANNED_WORD = re.compile("compl" + "ian", re.IGNORECASE)
TRAILER_ADVICE = re.compile(r"\b(?:remov|delet|strip|drop|omit)\w*", re.IGNORECASE)

CHECK_ARGS = ("check", "--base", "main")
RUN_ARGS = ("run", "--base", "main", "--brief")


def codes(findings) -> set[str]:
    return {finding.code for finding in findings}


def _findings_by_severity(data: dict) -> dict[str, set[str]]:
    grouped: dict[str, set[str]] = {"error": set(), "warning": set(), "notice": set()}
    for item in data.get("findings", []):
        sev = item.get("severity")
        if sev in grouped:
            grouped[sev].add(item["code"])
    return {
        "errors": grouped["error"],
        "warnings": grouped["warning"],
        "notices": grouped["notice"],
    }


class RepoCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        home = self.tmp / "home"
        home.mkdir()
        self.env = {
            **os.environ,
            "HOME": str(home),
            "PYTHONPATH": str(SRC),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test Author")
        self.git("config", "user.email", "author@example.com")
        self.git("config", "commit.gpgsign", "false")

    def git(self, *args: str, stdin: str | None = None) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=self.repo,
            env=self.env,
            input=stdin,
            check=True,
            capture_output=True,
            encoding="utf-8",
        ).stdout

    def commit(self, files: dict[str, str], message: str) -> str:
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-F", "-", stdin=message)
        return self.git("rev-parse", "HEAD").strip()

    def build(
        self,
        *,
        config: str = "",
        base: dict[str, str] | None = None,
        pr: dict[str, str] | None = None,
        message: str = "Fix greeting\n",
    ) -> tuple[str, str]:
        files = {"src/greet.py": "def greet():\n    return 'hi'\n", **(base or {})}
        if config:
            files[".no-slop-pr.yml"] = config
        base_sha = self.commit(files, "Initial commit\n")
        self.git("checkout", "-q", "-b", "pr")
        head_sha = self.commit({"src/greet.py": "def greet():\n    return 'hello'\n", **(pr or {})}, message)
        return base_sha, head_sha

    def evaluate(self, policy: AiPolicyConfig | None = None, **kwargs):
        return ap.evaluate(
            str(self.repo), "main", "HEAD", policy or AiPolicyConfig(), **kwargs
        )

    def body(self, text: str) -> str:
        path = self.tmp / "body.md"
        path.write_text(text, encoding="utf-8")
        return str(path)

    def cli(self, *args: str, env: dict[str, str] | None = None):
        return subprocess.run(
            [sys.executable, "-m", "no_slop_pr", *args],
            cwd=self.repo,
            env=env or self.env,
            capture_output=True,
            encoding="utf-8",
        )

    def check(self, *extra: str):
        proc = self.cli(*CHECK_ARGS, "--json", *extra)
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        data = json.loads(proc.stdout)
        return proc, data, _findings_by_severity(data)


class DetectionTests(unittest.TestCase):
    def test_ai_trailers(self) -> None:
        for key, value in (
            ("Co-Authored-By", "Claude <noreply@anthropic.com>"),
            ("Co-Authored-By", "ExampleClaude <noreply@anthropic.com>"),
            ("Co-Authored-By", "Claude Code <bot@example.com>"),
            ("Co-Authored-By", "Claude Opus 4 <bot@example.com>"),
            ("Co-Authored-By", "Claude"),
            ("Co-Authored-By", "Cursor Agent <cursoragent@cursor.com>"),
            ("Co-Authored-By", "Copilot <198982749+Copilot@users.noreply.github.com>"),
            ("co-authored-by", "Bot <1+devin-ai-integration[bot]@users.noreply.github.com>"),
            ("Co-Authored-By", "GPT-5 <bot@example.com>"),
            ("Generated-by", "Claude"),
            ("Assisted-by", "an LLM"),
            ("AI-Tool", "internal helper"),
        ):
            with self.subTest(key=key, value=value):
                self.assertTrue(ap.is_ai_trailer(key, value))

    def test_non_ai_trailers(self) -> None:
        for key, value in (
            ("Co-Authored-By", "Claude Dupont <claude@example.com>"),
            ("Co-Authored-By", "Claude <claude@example.com>"),
            ("Co-Authored-By", "Devin Smith <devin@example.com>"),
            ("Co-Authored-By", "Patsy Cline <patsy@example.com>"),
            ("Co-Authored-By", "Decline Bot <decline@example.com>"),
            ("Co-Authored-By", "dependabot[bot] <49699333+dependabot[bot]@users.noreply.github.com>"),
            ("Co-Authored-By", "renovate[bot] <29139614+renovate[bot]@users.noreply.github.com>"),
            ("Assisted-by", "Claude Dupont <claude@example.com>"),
            ("Generated-by", "protoc 27.1"),
            ("AI-Tool", ""),
            ("Signed-off-by", "Claude <noreply@anthropic.com>"),
        ):
            with self.subTest(key=key, value=value):
                self.assertFalse(ap.is_ai_trailer(key, value))

    def test_draft_footers(self) -> None:
        for line in (
            FOOTER,
            "🤖 SWE-agent",
            AI_TRAILER,
            "_Generated with Claude Code_",
            "Generated by GitHub Copilot",
            "This PR was written with OpenAI Codex.",
            "Generated with Claude Code on 2026-01-01",
            "<!-- Generated by OpenHands -->",
        ):
            with self.subTest(line=line):
                self.assertIsNotNone(ap.scan_draft_ai_footer(line))

    def test_draft_prose_is_not_a_footer(self) -> None:
        for line in (
            "Do not append Co-Authored-By: Claude trailers",
            "// selection created by cursor drag",
            "Created by cursor drag events",
            "Written by Claude Dupont",
            "Co-Authored-By: Claude Dupont <claude@example.com>",
        ):
            with self.subTest(line=line):
                self.assertIsNone(ap.scan_draft_ai_footer(line))

    def test_human_vendor_addresses_and_ambiguous_names_are_not_ai(self) -> None:
        for value in (
            "Jane Doe <jane@openai.com>",
            "Bob <bob@anthropic.com>",
            "Sam <sam@cursor.com>",
            "Devin <devin.smith@gmail.com>",
            "Cline <cline@example.com>",
            "Claude <claude@example.fr>",
        ):
            with self.subTest(human=value):
                self.assertFalse(ap.is_ai_trailer("Co-Authored-By", value))
        for value in (
            "Claude <noreply@anthropic.com>",
            "ExampleClaude <noreply@anthropic.com>",
            "Cursor Agent <cursoragent@cursor.com>",
            "Copilot <copilot@github.com>",
            "Aider <aider@aider.chat>",
            "Claude",
            "Devin",
            "Cline",
            "x <1+devin-ai-integration[bot]@users.noreply.github.com>",
        ):
            with self.subTest(ai=value):
                self.assertTrue(ap.is_ai_trailer("Co-Authored-By", value))

    def test_negative_ai_only_trailer_values_are_not_ai(self) -> None:
        for key in ("AI-Model", "AI-Tool", "AI-Agent", "AI-Assisted-By"):
            for value in ("none", "None.", "N/A", "n.a.", "NA", "no", "false", "`false`"):
                with self.subTest(key=key, value=value):
                    self.assertFalse(ap.is_ai_trailer(key, value))
        for value in ("Claude", "No, Claude", "nano-model"):
            with self.subTest(positive=value):
                self.assertTrue(ap.is_ai_trailer("AI-Tool", value))

    def test_robot_prose_is_not_a_footer(self) -> None:
        for line in (
            "🤖 Add Gemini provider",
            "🤖 Fix Claude prompt",
            "🤖 Gemini provider",
            "🤖 Fix generated Gemini client",
            "🤖 Add built-in Cursor support",
        ):
            with self.subTest(prose=line):
                self.assertIsNone(ap.scan_draft_ai_footer(line))
        for line in (
            "🤖 SWE-agent",
            "🤖 [Claude Code](https://claude.com)",
            "🤖 AI-generated code",
            "🤖 PR written entirely by Claude",
            "🤖 Gemini 2.5 Pro",
        ):
            with self.subTest(footer=line):
                self.assertIsNotNone(ap.scan_draft_ai_footer(line))

    def test_standalone_tool_footer_is_not_disclosure(self) -> None:
        link = "Generated with [Claude Code](https://claude.com)"
        for line in (
            link,
            f"🤖 {link}",
            FOOTER,
            "Co-Authored-By: Claude <noreply@anthropic.com>",
        ):
            with self.subTest(footer=line):
                self.assertTrue(ap.is_disclosure_empty(line, True))
                self.assertNotIn(
                    3, ap.mask_disclosure_section(f"## {MARKER}\n\n{line}\n", MARKER)
                )
        for line in (
            "Generated with Claude Code",
            f"{link}; I reviewed every line",
            "AI-Tool: Claude Code",
        ):
            with self.subTest(disclosure=line):
                self.assertFalse(ap.is_disclosure_empty(line, True))
                self.assertIn(
                    3, ap.mask_disclosure_section(f"## {MARKER}\n\n{line}\n", MARKER)
                )


class DisclosureParserTests(unittest.TestCase):
    def filled(self, text: str, known: bool = True) -> bool:
        return ap._body_has_disclosure(text, MARKER, known)

    def test_filled_variants(self) -> None:
        for text in (
            f"## {MARKER}\n\nUsed a tool for tests.\n",
            f"## {MARKER}: used a tool for tests\n",
            f"{MARKER}: used a tool for tests\n",
            f"- **{MARKER}:** used a tool for tests\n",
            f"**{MARKER}**\n\nUsed a tool for tests.\n",
            f"- [x] {MARKER}\n",
            "## ai  assistance   disclosure\n- [x] AI used\n- [ ] Not used\n",
        ):
            with self.subTest(text=text):
                self.assertTrue(self.filled(text))

    def test_empty_variants(self) -> None:
        for text in (
            "No marker at all\n",
            f"<!-- ## {MARKER}\nUsed a tool -->\n",
            f"## {MARKER}\n<!-- unclosed\nUsed a tool\n",
            f"## {MARKER}\n- [ ] AI used\n- [ ] Not used\n",
            f"- [ ] {MARKER}\n- [x] Tests added\n",
            f"{MARKER}: TODO\n\nUnrelated paragraph.\n",
            f"**{MARKER}:**\n\n**Summary:** fixes a bug\n",
            f"## {MARKER}\n\n## Summary\nText\n",
            *(
                f"## {MARKER}\n{value}\n"
                for value in (
                    "TODO",
                    "TBD.",
                    "...",
                    "…",
                    "_No response_",
                    "<fill>",
                    "None",
                    "N/A",
                    "no",
                )
            ),
        ):
            with self.subTest(text=text):
                self.assertFalse(self.filled(text))

    def test_negative_answer_is_valid_when_use_is_unknown(self) -> None:
        for value in ("None", "N/A"):
            with self.subTest(value=value):
                self.assertTrue(self.filled(f"## {MARKER}\n{value}\n", known=False))

    def test_spans_map_to_raw_lines(self) -> None:
        text = f"<!--\nnote\n-->\n## {MARKER}\nUsed a tool\n### Detail\nx\n## Next\ny\n"
        self.assertEqual(ap.find_disclosure_span(text, MARKER), (3, 7))
        self.assertEqual(ap.mask_disclosure_section(text, MARKER), {4, 5, 6, 7})
        self.assertIsNone(ap.find_disclosure_span("nothing", MARKER))

    def test_comment_blanking_keeps_line_count(self) -> None:
        text = "a\n<!-- b\nc --> d\n<!-- e\nf"
        cleaned = ap.strip_html_comments(text)
        self.assertEqual(len(cleaned.splitlines()), len(text.splitlines()))
        self.assertEqual(cleaned.split(), ["a", "d"])

    def test_marker_slug(self) -> None:
        self.assertEqual(ap.marker_to_trailer_key(MARKER), "AI-Assistance-Disclosure")
        self.assertEqual(ap.marker_to_trailer_key(" AI / use: "), "AI-use")


class GitHelperTests(RepoCase):
    def test_trailers_and_files(self) -> None:
        self.build(message="One\n\nRef: a:b\nNote: first\n  second\n")
        self.commit({}, "No trailers\n")
        commits = get_commit_trailers(str(self.repo), "main")
        self.assertEqual(
            [trailers for _, trailers in commits],
            [[], [("Ref", "a:b"), ("Note", "first second")]],
        )
        self.assertTrue(all(re.fullmatch(r"[0-9a-f]{40,64}", sha) for sha, _ in commits))
        self.assertEqual(get_commit_trailers(str(self.repo), "HEAD"), [])
        self.assertEqual(list_files_at_ref(str(self.repo), "main"), ["src/greet.py"])


class EvaluateTests(RepoCase):
    def test_clean_default_is_silent(self) -> None:
        self.build(base={"CONTRIBUTING.md": "AI use must be declared\n"})
        outcome = self.evaluate()
        self.assertEqual(outcome.findings, [])
        self.assertIsNone(outcome.summary["ai_used"])
        self.assertEqual(outcome.summary["disclosure_status"], "not_required")

    def test_val_014_body_text_is_not_a_trailer(self) -> None:
        self.build(message=f"Fix greeting\n\n{AI_TRAILER}\n\nClosing prose here.\n")
        for trailer in ("notice", "deny"):
            with self.subTest(trailer=trailer):
                outcome = self.evaluate(AiPolicyConfig(trailer=trailer))
                self.assertEqual(outcome.findings, [])

    def test_human_and_dependency_bot_coauthors(self) -> None:
        self.build(
            message="Fix greeting\n\n"
            "Co-Authored-By: Claude Dupont <claude@example.com>\n"
            "Co-Authored-By: dependabot[bot] <support@github.com>\n"
        )
        self.assertFalse(self.evaluate(AiPolicyConfig(trailer="deny")).has_ai_trailer)

    def test_disclosure_statuses(self) -> None:
        self.build()
        always = AiPolicyConfig(disclosure="always", location="pr_body")
        self.assertEqual(
            self.evaluate(AiPolicyConfig(disclosure="if_used")).disclosure_status,
            "unknown_use",
        )
        self.assertEqual(self.evaluate(always).disclosure_status, "unverified")
        blocking = self.evaluate(always, pr_body="Nothing\n")
        self.assertEqual(blocking.disclosure_status, "missing")
        self.assertEqual({f.severity for f in blocking.findings}, {"error"})
        relaxed = self.evaluate(always, pr_body="Nothing\n", disclosure_blocking=False)
        self.assertEqual(codes(relaxed.findings), {"AI_DISCLOSURE_MISSING"})
        self.assertEqual({f.severity for f in relaxed.findings}, {"warning"})

    def test_commit_trailer_disclosure(self) -> None:
        self.build(message="Fix greeting\n\nai-assistance-disclosure: Used for tests\n")
        outcome = self.evaluate(
            AiPolicyConfig(disclosure="always", location="commit_trailer")
        )
        self.assertEqual(outcome.disclosure_location, "commit_trailer")
        self.assertEqual(codes(outcome.findings), {"AI_DISCLOSURE_FOUND"})

    def test_val_021_pointers_use_base_only(self) -> None:
        self.build(
            base={
                "CONTRIBUTING.md": "Intro\nAI use needs zebra-phrase approval\n",
                ".github/PULL_REQUEST_TEMPLATE/bug.md": "Did an LLM help?\n",
                "src/notes.md": "AI\n",
            },
            pr={"CONTRIBUTING.md": "AI is welcome\nAI is great\nAI everywhere\n"},
        )
        outcome = self.evaluate(ai_used=True)
        self.assertEqual(
            outcome.pointers,
            [".github/PULL_REQUEST_TEMPLATE/bug.md:1", "CONTRIBUTING.md:2"],
        )
        self.assertNotIn("zebra-phrase", repr(outcome))

    def test_val_021_pointer_cap(self) -> None:
        self.build(base={"CONTRIBUTING.md": "AI rule\n" * 25})
        self.assertEqual(len(self.evaluate(ai_used=True).pointers), 20)


class CheckAndReviewCliTests(RepoCase):
    def test_val_010_default_trailer_warns(self) -> None:
        self.build(message=AI_MESSAGE)
        proc, data, found = self.check()
        self.assertEqual(proc.returncode, 0)
        self.assertIn("AI_TRAILER_PRESENT", found["warnings"])
        self.assertTrue(data["ai_policy"]["has_ai_trailer"])
        human = self.cli(*CHECK_ARGS)
        messages = [item["message"] for item in data["findings"]] + [item["message"] for item in data["notices"]]
        for output in (*messages, proc.stderr, human.stdout, human.stderr):
            self.assertIsNone(TRAILER_ADVICE.search(output))

    def test_val_011_deny_blocks(self) -> None:
        self.build(config="ai_policy:\n  trailer: deny\n", message=AI_MESSAGE)
        proc, _, found = self.check()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("FORBIDDEN_AI_TRAILER", found["errors"])

    def test_val_012_conflicting_config(self) -> None:
        location = "ai_policy:\n  location: commit_trailer\n"
        for index, (config, key) in enumerate(
            (
                (location + "  trailer: deny\n", "trailer"),
                (location + "checks:\n  block_ai_trailers: true\n", "block_ai_trailers"),
            )
        ):
            with self.subTest(key=key):
                self.git("checkout", "-q", "--orphan", f"base{index}")
                self.commit(
                    {"src/greet.py": "def greet(): return 'hi'\n", ".no-slop-pr.yml": config},
                    "Base\n",
                )
                self.git("branch", "-f", "main", "HEAD")
                self.git("checkout", "-q", "-b", f"pr{index}")
                self.commit({"src/greet.py": "def greet(): return 'hello'\n"}, "Fix greeting\n")
                proc = self.cli(*CHECK_ARGS)
                self.assertEqual(proc.returncode, 2)
                output = proc.stdout + proc.stderr
                self.assertIn(key, output)
                self.assertIn("location", output)

    def test_val_013_legacy_key(self) -> None:
        self.build(message=AI_MESSAGE)
        legacy_true = {"checks": {"block_ai_trailers": True}}
        for raw, expected in (
            ({"checks": {"block_ai_trailers": False}}, set()),
            (legacy_true, {"FORBIDDEN_AI_TRAILER"}),
            ({**legacy_true, "ai_policy": {"trailer": "notice"}}, {"AI_TRAILER_PRESENT"}),
        ):
            with self.subTest(raw=raw):
                outcome = self.evaluate(build_config(raw).ai_policy)
                self.assertEqual(codes(outcome.findings), expected)

    def test_val_015_016_017_disclosure(self) -> None:
        self.build(config="ai_policy:\n  disclosure: always\n  location: pr_body\n")
        proc, _, found = self.check()
        self.assertEqual(proc.returncode, 0)
        self.assertIn("AI_DISCLOSURE_UNVERIFIED", found["warnings"])

        empty = self.body(f"## {MARKER}\nNone\n")
        proc, _, found = self.check("--ai-used", "yes", "--pr-body-file", empty)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("AI_DISCLOSURE_MISSING", found["errors"])

        filled = self.body(f"## {MARKER}\nUsed a tool for tests.\n")
        proc, _, found = self.check("--ai-used", "yes", "--pr-body-file", filled)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("AI_DISCLOSURE_FOUND", found["notices"])
        human = self.cli(*CHECK_ARGS, "--pr-body-file", filled)
        for output in (proc.stdout, human.stdout):
            self.assertIn("disclosure found", output)
            self.assertIsNone(BANNED_WORD.search(output))

    def test_val_018_forbidden_contribution(self) -> None:
        self.build(config="ai_policy:\n  contribution: forbidden\n")
        proc, data, found = self.check("--ai-used", "yes")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("AI_CONTRIBUTION_FORBIDDEN", found["errors"])
        messages = [item["message"] for item in data["findings"]] + [item["message"] for item in data["notices"]]
        for output in (*messages, proc.stderr):
            self.assertIsNone(TRAILER_ADVICE.search(output))

    def test_val_022_contradiction(self) -> None:
        self.build(message=AI_MESSAGE)
        proc, data, found = self.check("--ai-used", "no")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("AI_USE_CONTRADICTION", found["warnings"])
        self.assertIs(data["ai_policy"]["ai_used"], True)

    def test_unreadable_body_file(self) -> None:
        self.build()
        proc = self.cli(*CHECK_ARGS, "--pr-body-file", str(self.tmp / "missing.md"))
        self.assertEqual(proc.returncode, 2)

    def test_disclosure_section_coexists_with_deny(self) -> None:
        self.build(
            config="ai_policy:\n  trailer: deny\n  disclosure: always\n"
            "  location: pr_body\n"
        )
        text = f"## {MARKER}\nGenerated with Claude Code\n\n## Notes\nDone.\n"
        proc, _, found = self.check("--pr-body-file", self.body(text))
        self.assertEqual(proc.returncode, 0)
        self.assertIn("AI_DISCLOSURE_FOUND", found["notices"])
        self.assertNotIn("FORBIDDEN_AI_TRAILER", found["errors"])

        proc, _, found = self.check("--pr-body-file", self.body(f"{text}\n{FOOTER}\n"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("FORBIDDEN_AI_TRAILER", found["errors"])

    def test_empty_disclosure_followed_by_tool_footer_is_not_masked(self) -> None:
        self.build(
            config="ai_policy:\n  trailer: deny\n  disclosure: always\n"
            "  location: pr_body\n"
        )
        text = f"## {MARKER}\n\n{FOOTER}\n"
        proc, _, found = self.check("--ai-used", "yes", "--pr-body-file", self.body(text))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("FORBIDDEN_AI_TRAILER", found["errors"])
        self.assertIn("AI_DISCLOSURE_MISSING", found["errors"])
        self.assertNotIn("AI_DISCLOSURE_FOUND", found["notices"])

    def test_pr_body_file_scans_secrets_local_paths_and_deduplicates_draft(self) -> None:
        self.build(config="checks:\n  extra_blocked_patterns: ['FORBIDDEN_TAG_XYZ']\n")
        token = "ghp_" + "1234567890abcdefghij1234567890"
        local_path = "/Users" + "/exampledev/work/app.py"
        body_path = self.body(
            f"Token: {token}\nPath: {local_path}\nTag: FORBIDDEN_TAG_XYZ\n"
        )
        proc, data, found = self.check("--ai-used", "yes", "--pr-body-file", body_path)
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(
            {"SECRET_LEAK", "LOCAL_PATH_LEAK", "BLOCKED_PATTERN_MATCH"}.issubset(
                found["errors"]
            )
        )
        # Same file via --draft and --pr-body-file (plus symlink) must not double-report
        sym = self.tmp / "body-link.md"
        sym.symlink_to(body_path)
        proc2, data2, _ = self.check(
            "--ai-used", "yes", "--draft", body_path, "--pr-body-file", str(sym)
        )
        self.assertEqual(proc2.returncode, 1)
        self.assertEqual(
            [f["code"] for f in data2["findings"]],
            [f["code"] for f in data["findings"]],
        )

    def test_non_utf8_pr_body_and_legacy_block_ai_trailers_in_review(self) -> None:
        self.build(config="checks:\n  block_ai_trailers: true\n")
        cp1252_body = self.tmp / "cp1252.md"
        cp1252_body.write_bytes(b"Fixes \x93smart quotes\x94 cleanly.\n")
        proc = self.cli(*CHECK_ARGS, "--json", "--pr-body-file", str(cp1252_body))
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

        stub = self.tmp / "stub_reviewer_compat.py"
        stub.write_text(
            "import json, sys\n"
            "sys.stdin.read()\n"
            "print(json.dumps({\n"
            "  'verdict': 'SHIP',\n"
            "  'reviewer_model': 'gemini-2.5-pro',\n"
            "  'summary': 'Looks minimal.',\n"
            "  'caller_reachability': 'verified',\n"
            "  'niche_preconditions': [],\n"
            "  'failure_mode_hits': [],\n"
            "  'evidence_refs': ['src/greet.py:1'],\n"
            "  'findings': [],\n"
            "}))\n",
            encoding="utf-8",
        )
        # 1) Non-UTF-8 cp1252 body must succeed in review (not exit 2)
        rev_cp = self.cli(
            "review", "--base", "main", "--agent", "custom",
            "--cmd", f"{sys.executable} {stub}",
            "--author-model", "claude-opus-5",
            "--pr-body", str(cp1252_body),
            "--out", str(self.tmp / "receipt-cp1252.json"),
            "--json",
        )
        self.assertEqual(rev_cp.returncode, 0, rev_cp.stderr + rev_cp.stdout)

        # 2) Legacy checks.block_ai_trailers: true + footer in review --pr-body must not newly block
        footer_body = self.body(f"Fixes greeting.\n\n{FOOTER}\n")
        rev_ft = self.cli(
            "review", "--base", "main", "--agent", "custom",
            "--cmd", f"{sys.executable} {stub}",
            "--author-model", "claude-opus-5",
            "--pr-body", footer_body,
            "--out", str(self.tmp / "receipt-footer.json"),
            "--json",
        )
        self.assertEqual(rev_ft.returncode, 0, rev_ft.stderr + rev_ft.stdout)

        # 3) check --pr-body-file with checks.block_ai_trailers: true still blocks footer
        chk_ft, _, chk_found = self.check("--pr-body-file", footer_body)
        self.assertEqual(chk_ft.returncode, 1)
        self.assertIn("FORBIDDEN_AI_TRAILER", chk_found["errors"])

    def test_review_prompt_has_no_policy_text_and_json_has_ai_policy(self) -> None:
        self.build(
            config="ai_policy:\n  disclosure: always\n  location: pr_body\n",
            base={"CONTRIBUTING.md": "AI use needs zebra-phrase approval\n"},
        )
        pr_body = self.body(f"## {MARKER}\nUsed Claude for tests.\n")
        prompt_proc = self.cli(
            "review", "--base", "main", "--print-prompt", "--ai-used", "yes",
            "--pr-body-file", pr_body,
        )
        self.assertEqual(prompt_proc.returncode, 0, prompt_proc.stderr)
        self.assertNotIn("zebra-phrase", prompt_proc.stdout)

        # Fake custom reviewer returning SHIP JSON
        stub = self.tmp / "stub_reviewer.py"
        stub.write_text(
            "import json, sys\n"
            "sys.stdin.read()\n"
            "print(json.dumps({\n"
            "  'verdict': 'SHIP',\n"
            "  'reviewer_model': 'gemini-2.5-pro',\n"
            "  'summary': 'Looks minimal.',\n"
            "  'caller_reachability': 'verified',\n"
            "  'niche_preconditions': [],\n"
            "  'failure_mode_hits': [],\n"
            "  'evidence_refs': ['src/greet.py:1'],\n"
            "  'findings': [],\n"
            "}))\n",
            encoding="utf-8",
        )
        out_receipt = self.tmp / "receipt.json"
        rev_proc = self.cli(
            "review", "--base", "main", "--agent", "custom",
            "--cmd", f"{sys.executable} {stub}",
            "--author-model", "claude-opus-5",
            "--ai-used", "yes",
            "--pr-body-file", pr_body,
            "--out", str(out_receipt),
            "--json",
        )
        self.assertEqual(rev_proc.returncode, 0, rev_proc.stderr + rev_proc.stdout)
        payload = json.loads(rev_proc.stdout)
        self.assertIsInstance(payload.get("ai_policy"), dict)
        self.assertEqual(payload["ai_policy"]["disclosure_status"], "found")
        self.assertEqual(payload["ai_policy"]["disclosure_found_in"], "pr_body")
        self.assertNotIn("zebra-phrase", rev_proc.stdout)


class RunPolicyTests(RepoCase):
    def snapshot(self) -> dict[str, bytes]:
        return {
            str(path.relative_to(self.tmp)): path.read_bytes()
            for path in sorted(self.tmp.rglob("*"))
            if path.is_file() and path != self.repo / ".git" / "index"
        }

    def test_val_019_fresh_dry_run_and_resume_write_nothing(self) -> None:
        base_sha, _ = self.build(config="ai_policy:\n  contribution: forbidden\n")
        self.git("checkout", "-q", "main")
        brief = self.tmp / "brief.md"
        brief.write_text("# Fix greeting\n\nThe greeting is wrong.\n", encoding="utf-8")
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        invoked = self.tmp / "agent-invoked"
        for name in ("claude", "codex", "gemini"):
            stub = bin_dir / name
            stub.write_text(f"#!/bin/sh\ntouch '{invoked}'\n", encoding="utf-8")
            stub.chmod(0o755)
        env = {**self.env, "PATH": f"{bin_dir}{os.pathsep}{self.env['PATH']}"}
        state_dir = self.tmp / "fresh-state"
        before = self.snapshot()
        model_flags = ("--coder-model", "claude-opus-5", "--reviewer-model", "gemini-2.5-pro")
        for extra in (
            (*model_flags, "--state-dir", str(state_dir)),
            (*model_flags, "--dry-run", "--state-dir", str(state_dir)),
        ):
            with self.subTest(extra=extra):
                proc = self.cli(*RUN_ARGS, str(brief), *extra, env=env)
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn("AI_CONTRIBUTION_FORBIDDEN", proc.stderr)
                self.assertIn("do not submit this contribution", proc.stderr)
                self.assertFalse(invoked.exists())
                self.assertFalse(state_dir.exists())
                self.assertEqual(self.snapshot(), before)

        # Resume path: existing state dir must remain byte-identical
        existing_state = self.tmp / "existing-state"
        save_state(
            str(existing_state),
            RunState(
                run_id="run-val019",
                repo_root=str(self.repo.resolve()),
                base_ref="main",
                base_sha=base_sha,
                brief=TaskBrief(source="brief", trust="trusted", title="Fix greeting", body="Wrong greeting"),
                phase="init",
                run_options={
                    "coder_agent": "custom",
                    "coder_cmd": f"touch {invoked}",
                    "coder_model": "claude-opus-5",
                    "reviewer_agent": "custom",
                    "reviewer_cmd": f"touch {invoked}",
                    "reviewer_model": "gemini-2.5-pro",
                },
            ),
        )
        state_before = (existing_state / "state.json").read_bytes()
        proc = self.cli("run", "--resume", str(existing_state), env=env)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("AI_CONTRIBUTION_FORBIDDEN", proc.stderr)
        self.assertFalse(invoked.exists())
        self.assertEqual((existing_state / "state.json").read_bytes(), state_before)

    def test_policy_block_maps_to_exit_1(self) -> None:
        cfg = build_config({"ai_policy": {"contribution": "forbidden"}})
        with self.assertRaises(run_command._PolicyBlockedError) as caught:
            run_command._enforce_contribution_policy(cfg)
        with mock.patch.object(
            run_command, "_run_pipeline_cli", side_effect=caught.exception
        ):
            self.assertEqual(run_command.run_pipeline_command(mock.MagicMock()), 1)
        run_command._enforce_contribution_policy(build_config({}))


class DraftTests(RepoCase):
    @staticmethod
    def fields(template: str) -> set[str]:
        return {name for _, name, _, _ in string.Formatter().parse(template) if name}

    def test_facts_template_has_no_agent_prose(self) -> None:
        fields = self.fields(prompts.PR_FACTS_TEMPLATE)
        self.assertFalse(fields & {"coder_summary", "repro_red_output_tail"})
        self.assertLessEqual(
            {
                "diff_stat",
                "changed_files",
                "repro_command",
                "repro_red_exit_code",
                "repro_green_exit_code",
                "check_verdict",
            },
            fields,
        )

    def test_facts_template_fields_are_supplied(self) -> None:
        added = {"changed_files", "changed_file_count", "disclosure_note"}
        supplied = self.fields(prompts.PR_DRAFT_TEMPLATE) | added
        self.assertEqual(self.fields(prompts.PR_FACTS_TEMPLATE) - supplied, set())

    def test_val_020_human_written_omits_sentinel_and_lists_facts(self) -> None:
        sentinel = "UNIQUE-CODER-SENTINEL-XYZ-991"
        base_sha, head_sha = self.build()
        state = RunState(
            run_id="run-val020",
            repo_root=str(self.repo.resolve()),
            base_ref="main",
            base_sha=base_sha,
            brief=TaskBrief(source="brief", trust="trusted", title="Fix greeting", body="Details"),
            worktree_path=str(self.repo.resolve()),
            branch_name="pr",
            phase="verified",
            repro_command="python3 -m unittest",
            repro_red_exit_code=1,
            repro_red_output_tail=f"red output {sentinel}",
        )
        chk = CheckResult(
            "oss-pr", "pr", head_sha, [], "main",
            DiffMetrics(prod_files=["src/greet.py"], prod_added=1, prod_deleted=1),
        )
        rev = runner.ReviewStageResult(
            passed=True, verdict="SHIP", receipt_path="/tmp/rev.json",
            summary="ok", reviewer_model="gemini-2.5-pro", caller_reachability="verified",
            findings=[], verify_errors=[], payload={},
        )
        att = AttemptRecord(round_num=1, repro_exit_code=0, test_exit_code=0, check_verdict="PASS", review_verdict="SHIP", head_sha=head_sha, coder_summary=sentinel, coder_model_used="claude-opus-5")
        opts = runner.RunOptions(
            repo_root=str(self.repo.resolve()),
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
            repro_cmd="python3 -m unittest",
            test_cmd="python3 -m unittest tests/test_greet.py",
            max_rounds=2,
            timeout=60,
            cmd_timeout=60,
            state_dir=str(self.tmp / "state"),
            worktree_dir=str(self.repo.resolve()),
            branch_name="pr",
        )
        draft = runner.render_pr_draft(
            state,
            coder_summary=sentinel,
            diff_stat=" src/greet.py | 2 +-\n 1 file changed, 1 insertion(+), 1 deletion(-)",
            check_result=chk,
            review_result=rev,
            options=opts,
            last_attempt=att,
            ai_policy=AiPolicyConfig(description="human_written", disclosure="always", location="pr_body"),
            changed_files=["src/greet.py"],
        )
        self.assertNotIn(sentinel, draft)
        self.assertIn("src/greet.py", draft)
        self.assertIn("1 file changed", draft)
        self.assertIn("python3 -m unittest", draft)
        self.assertIn("exit code", draft.lower())
        self.assertIn("PASS", draft)
        self.assertIn(MARKER, draft)
        self.assertIsNone(BANNED_WORD.search(draft))
        self.assertIsNone(re.search(r"\b(?:remov|delet|strip|drop|omit)\w*.{0,40}trailer|trailer.{0,40}\b(?:remov|delet|strip|drop|omit)\w*", draft, re.IGNORECASE))

    def test_disclosure_note(self) -> None:
        self.assertEqual(runner._disclosure_human_action_note(None), "")
        self.assertEqual(runner._disclosure_human_action_note(AiPolicyConfig()), "")
        for disclosure in ("always", "if_used"):
            note = runner._disclosure_human_action_note(
                AiPolicyConfig(disclosure=disclosure)
            )
            self.assertIn(MARKER, note)
            self.assertIsNone(BANNED_WORD.search(note))
            self.assertIsNone(ap.find_disclosure_span(note, MARKER))

    def test_run_internal_gate_disclosure_non_blocking_and_no_trailer(self) -> None:
        self.build(config="ai_policy:\n  disclosure: always\n  location: pr_body\n")
        cfg = build_config({"ai_policy": {"disclosure": "always", "location": "pr_body"}})
        res = runner.run_check(
            str(self.repo), cfg, base_ref="main", head_ref="HEAD",
            ai_used=True, disclosure_blocking=False,
        )
        self.assertTrue(res.passed, res.findings)
        self.assertIn("AI_DISCLOSURE_UNVERIFIED", codes(res.warnings))


if __name__ == "__main__":
    unittest.main()
