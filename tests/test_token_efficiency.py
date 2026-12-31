"""Zero-network unit tests for Slice 2: Pre-Hydrator, Handoff/Prefix Invariance, Usage & Budget Guard."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import stat
import sys
import unittest
from typing import Any

from tests.helpers import FakeAgentBin, TempGitRepo

from no_slop_pr.cli import main
from no_slop_pr.commands.review import build_prompt as build_review_prompt
from no_slop_pr.models import PipelineError, RunState, StageUsage, TaskBrief
from no_slop_pr.pipeline import (
    DEFAULT_HANDOFF_MAX_BYTES,
    DYNAMIC_PAYLOAD_SEPARATOR,
    StageHandoff,
    UsageLedger,
    build_handoff_json,
    hydrate_context,
    load_state,
    parse_usage_from_output,
    render_usage_table_markdown,
    split_cache_stable_prompt,
    validate_resumable_state,
)
from no_slop_pr.pipeline.runner import _build_fix_prompt, _build_repro_prompt
from no_slop_pr.prompts import FIX_PROMPT, REPRO_PROMPT, REVIEW_PROMPT


def _write_exec(path: str, code: str) -> str:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f"#!{sys.executable}\n{code}")
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
    return path


def _triage_json(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "verdict": "GO",
        "reviewer_model": "gemini-2.5-pro",
        "summary": "Reachable None crash in parse().",
        "caller_reachability": "verified",
        "complexity_tier": "L1",
        "niche_preconditions": [],
        "risk_flags": [],
        "minimal_fix_plan": "Guard None in src/svc.py and add deterministic unit test.",
        "evidence_refs": ["src/svc.py:1"],
    }
    data.update(overrides)
    return data


def _review_json(verdict: str = "SHIP", **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "verdict": verdict,
        "reviewer_model": "gemini-2.5-pro",
        "summary": "Minimal root-cause fix verified." if verdict == "SHIP" else "Needs simplification.",
        "caller_reachability": "verified",
        "niche_preconditions": [],
        "failure_mode_hits": [] if verdict == "SHIP" else ["over_engineered_fix"],
        "findings": [] if verdict == "SHIP" else [{"file": "src/svc.py", "reason": "extra var", "fix": "inline it"}],
        "evidence_refs": ["tests/test_repro.py"],
    }
    data.update(overrides)
    return data


class TestPreHydrator(unittest.TestCase):
    def test_python_ast_symbol_and_traceback_extraction_on_large_file(self) -> None:
        with TempGitRepo() as repo:
            helpers = "\n\n".join(
                f"def unrelated_helper_{i}(x):\n" + "\n".join(f"    v_{j} = x + {j}" for j in range(25)) + f"\n    return v_0 + {i}"
                for i in range(18)
            )
            big_py = (
                "import hashlib\nimport os\n\n"
                f"{helpers}\n\n"
                "def compute_checksum(payload: str | None) -> str:\n"
                "    # TARGET_MARKER_CHECKSUM\n"
                "    return hashlib.sha256(payload.encode('utf-8')).hexdigest()\n\n"
                "class DataParser:\n"
                "    def unrelated_method(self):\n"
                + "\n".join(f"        x_{k} = {k}" for k in range(90))
                + "\n        return 0\n\n"
                "    def normalize_entry(self, raw: str | None) -> str:\n"
                "        # TARGET_MARKER_NORMALIZE\n"
                "        return raw.strip().lower()\n"
            )
            self.assertGreater(len(big_py.splitlines()), 500)
            repo.write("src/pkg/engine.py", big_py)
            repo.write(
                "tests/test_engine.py",
                "import unittest\n\n"
                "class TestEngine(unittest.TestCase):\n"
                "    def test_checksum_valid(self):\n"
                "        self.assertTrue(True)\n\n"
                "    def test_normalize_basic(self):\n"
                "        self.assertTrue(True)\n",
            )
            repo.commit("chore: add large python engine")

            brief = TaskBrief(
                source="brief",
                trust="trusted",
                title="Crash in compute_checksum and DataParser.normalize_entry",
                body="Calling compute_checksum(None) or DataParser.normalize_entry(None) in src/pkg/engine.py fails.",
            )
            res = hydrate_context(repo.root, brief, max_bytes=25_000, max_file_lines=350)
            self.assertEqual(res.files_included, ["src/pkg/engine.py"])
            self.assertIn("compute_checksum", res.symbols_matched)
            self.assertIn("DataParser.normalize_entry", res.symbols_matched)
            self.assertEqual(res.related_tests, ["tests/test_engine.py"])
            self.assertIn("import hashlib", res.context_block)
            self.assertIn("TARGET_MARKER_CHECKSUM", res.context_block)
            self.assertIn("TARGET_MARKER_NORMALIZE", res.context_block)
            self.assertNotIn("unrelated_helper_5", res.context_block)
            self.assertNotIn("unrelated_method", res.context_block)
            self.assertIn("TestEngine(test_checksum_valid, test_normalize_basic)", res.context_block)
            self.assertLessEqual(res.bytes_total, 25_000)
            self.assertEqual(res.bytes_total, len(res.context_block.encode("utf-8")))
            self.assertFalse(res.truncated)

            # Traceback line-number hit extracts enclosing function even without symbol name
            target_line = next(
                idx for idx, ln in enumerate(big_py.splitlines(), start=1) if "TARGET_MARKER_CHECKSUM" in ln
            )
            tb_brief = TaskBrief(
                source="brief",
                trust="trusted",
                title="Traceback crash",
                body=f'Traceback:\n  File "src/pkg/engine.py", line {target_line}, in <module>\nAttributeError\n',
            )
            res_tb = hydrate_context(repo.root, tb_brief)
            self.assertIn("TARGET_MARKER_CHECKSUM", res_tb.context_block)
            self.assertNotIn("unrelated_helper_3", res_tb.context_block)

    def test_clip_large_file_without_hit_and_non_python_line_windowing(self) -> None:
        with TempGitRepo() as repo:
            py_lines = [f"ITEM_{i} = {i}" for i in range(1, 451)]
            repo.write("src/constants.py", "\n".join(py_lines) + "\n")
            ts_lines = [f"export const line_{i} = {i};" for i in range(1, 451)]
            repo.write("web/router.ts", "\n".join(ts_lines) + "\n")
            repo.write("web/router.test.ts", "test('router', () => {});\n")
            repo.commit("chore: add large files")

            # Large Python file without symbol/line hit is clipped head+tail with omission marker
            brief_py = TaskBrief(
                source="brief",
                trust="trusted",
                title="Check src/constants.py",
                body="Review constants table in src/constants.py.",
            )
            res_py = hydrate_context(repo.root, brief_py, max_file_lines=350)
            self.assertIn("src/constants.py", res_py.files_included)
            self.assertIn("[... omitted ", res_py.context_block)
            self.assertIn("ITEM_1 = 1", res_py.context_block)
            self.assertIn("ITEM_450 = 450", res_py.context_block)
            self.assertNotIn("ITEM_280 = 280", res_py.context_block)

            # Non-Python file with line hit extracts +/- window_lines around hit
            brief_ts = TaskBrief(
                source="brief",
                trust="trusted",
                title="Crash in router",
                body="Failure occurs at web/router.ts:260 when path is empty.",
            )
            res_ts = hydrate_context(repo.root, brief_ts, window_lines=10)
            self.assertIn("web/router.ts", res_ts.files_included)
            self.assertIn("web/router.test.ts", res_ts.related_tests)
            self.assertIn("line_260 = 260", res_ts.context_block)
            self.assertIn("line_250 = 250", res_ts.context_block)
            self.assertIn("line_270 = 270", res_ts.context_block)
            self.assertNotIn("line_100 = 100", res_ts.context_block)
            self.assertNotIn("line_400 = 400", res_ts.context_block)

    def test_vague_brief_without_file_paths_scans_tracked_files_by_symbol(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/lexer.py", "def parse_token_stream(raw: str) -> list[str]:\n    return raw.split()\n")
            repo.write("src/other.py", "def unrelated() -> int:\n    return 1\n")
            repo.write("tests/test_lexer.py", "def test_tokens():\n    assert True\n")
            repo.commit("chore: init")

            brief = TaskBrief(
                source="brief",
                trust="trusted",
                title="Bug in parse_token_stream",
                body="Calling parse_token_stream(None) fails with AttributeError.",
            )
            res = hydrate_context(repo.root, brief)
            self.assertEqual(res.files_included, ["src/lexer.py"])
            self.assertIn("parse_token_stream", res.symbols_matched)
            self.assertEqual(res.related_tests, ["tests/test_lexer.py"])

    def test_hard_max_bytes_cap_utf8_and_zero_disable(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/wide.py", "def greet():\n    return '" + ("中文🔥" * 400) + "'\n")
            repo.commit("chore: init")
            brief = TaskBrief(
                source="brief",
                trust="trusted",
                title="Fix src/wide.py greet",
                body="Update greet() in src/wide.py.",
            )
            for cap in (600, 120, 32):
                with self.subTest(cap=cap):
                    res = hydrate_context(repo.root, brief, max_bytes=cap)
                    raw_bytes = res.context_block.encode("utf-8")
                    self.assertLessEqual(len(raw_bytes), cap)
                    self.assertEqual(res.bytes_total, len(raw_bytes))
                    self.assertTrue(res.truncated)

            disabled = hydrate_context(repo.root, brief, max_bytes=0)
            self.assertEqual(disabled.context_block, "")
            self.assertEqual(disabled.files_included, [])
            self.assertEqual(disabled.symbols_matched, [])
            self.assertEqual(disabled.related_tests, [])
            self.assertEqual(disabled.bytes_total, 0)
            self.assertFalse(disabled.truncated)

    def test_security_rejects_symlink_escapes_traversal_binaries_lockfiles_and_git(self) -> None:
        with TempGitRepo() as repo:
            outside_secret = repo.write_external("outside_secret.py", "SECRET_TOKEN_OUTSIDE = 'DO_NOT_READ'\n")
            outside_dir = os.path.join(repo.external_dir, "ext_dir")
            os.makedirs(outside_dir, exist_ok=True)
            with open(os.path.join(outside_dir, "leak.py"), "w", encoding="utf-8") as fh:
                fh.write("DIR_ESCAPE_SECRET = 'LEAKED'\n")

            repo.write("src/safe.py", "def safe_fn():\n    return 42\n")
            repo.write_bytes("src/binary.py", b"def fake():\n\x00\x01\x02BINARY_SECRET\n")
            repo.write("package-lock.json", '{"name": "LOCK_SECRET"}\n')
            repo.write("pnpm-lock.yaml", "lockfileVersion: 9 # PNPM_SECRET\n")
            repo.write("yarn.lock", "# YARN_SECRET\n")
            repo.write("uv.lock", "# UV_SECRET\n")
            repo.write("Cargo.lock", "# CARGO_SECRET\n")
            repo.write("poetry.lock", "# POETRY_SECRET\n")
            repo.write("go.sum", "mod v1 h1:GOSUM_SECRET\n")
            repo.write("assets/logo.svg", "<svg>SVG_SECRET</svg>\n")
            repo.write_bytes("assets/icon.png", b"\x89PNG\r\n\x1a\nPNG_SECRET")
            repo.write("node_modules/pkg/index.js", "module.exports = 'NODE_MOD_SECRET';\n")
            repo.write(".venv/lib/mod.py", "VENV_SECRET = 1\n")
            repo.commit("chore: add files")

            os.symlink(outside_secret, os.path.join(repo.root, "src", "escape.py"))
            os.symlink(outside_dir, os.path.join(repo.root, "src", "ext_link"))
            os.symlink(os.path.join(repo.root, ".git", "config"), os.path.join(repo.root, "src", "git_link.py"))

            brief = TaskBrief(
                source="brief",
                trust="trusted",
                title="Check security targets",
                body=(
                    "Inspect src/safe.py, src/escape.py, src/ext_link/leak.py, ../outside_secret.py, "
                    "src/git_link.py, .git/config, src/binary.py, package-lock.json, pnpm-lock.yaml, "
                    "yarn.lock, uv.lock, Cargo.lock, poetry.lock, go.sum, assets/logo.svg, "
                    "assets/icon.png, node_modules/pkg/index.js, .venv/lib/mod.py."
                ),
            )
            res = hydrate_context(repo.root, brief)
            self.assertEqual(res.files_included, ["src/safe.py"])
            for forbidden in (
                "DO_NOT_READ",
                "DIR_ESCAPE_SECRET",
                "BINARY_SECRET",
                "LOCK_SECRET",
                "PNPM_SECRET",
                "YARN_SECRET",
                "UV_SECRET",
                "CARGO_SECRET",
                "POETRY_SECRET",
                "GOSUM_SECRET",
                "SVG_SECRET",
                "PNG_SECRET",
                "NODE_MOD_SECRET",
                "VENV_SECRET",
                "[core]",
            ):
                self.assertNotIn(forbidden, res.context_block)


class TestStageHandoffAndCachePrefix(unittest.TestCase):
    def test_build_handoff_json_always_valid_and_within_1536_bytes(self) -> None:
        huge = StageHandoff(
            from_stage="review",
            to_stage="fix",
            round_num=2,
            target_files=[f"src/module_{i}/deep_component_{i}.py" for i in range(60)],
            locked_repro_files=[f"tests/test_repro_{i}.py" for i in range(30)],
            repro_cmd="python3 -m unittest " + " ".join(f"tests/test_{i}.py" for i in range(30)),
            repro_red_exit=1,
            confirmed_facts=[f"Fact #{i}: 中文细节🔥 " + ("x" * 300) for i in range(30)],
            blocking_reasons=[f"REVIEW_FINDING [src/a_{i}.py]: " + ("reason " * 50) + "\ud800" for i in range(25)],
            invariants=[f"Invariant #{i}: " + ("must hold " * 40) for i in range(20)],
            summary="Summary " + ("详情🔥 " * 300),
        )
        raw = build_handoff_json(huge, max_bytes=DEFAULT_HANDOFF_MAX_BYTES)
        encoded = raw.encode("utf-8")
        self.assertLessEqual(len(encoded), DEFAULT_HANDOFF_MAX_BYTES)
        parsed = json.loads(raw)
        self.assertEqual(parsed["from_stage"], "review")
        self.assertEqual(parsed["to_stage"], "fix")
        self.assertEqual(parsed["round_num"], 2)

        for cap in (512, 200, 80, 10):
            with self.subTest(cap=cap):
                tight = build_handoff_json(huge, max_bytes=cap)
                self.assertLessEqual(len(tight.encode("utf-8")), cap)
                self.assertIsInstance(json.loads(tight), dict)

    def test_cache_stable_prompt_prefix_byte_identical_across_rounds(self) -> None:
        brief = TaskBrief(
            source="brief",
            trust="trusted",
            title="Fix parse(None)",
            body="Calling parse(None) raises AttributeError.",
        )
        state = RunState(
            run_id="20261231-000001-fix-parse-abc123",
            repo_root="/tmp/repo",
            base_ref="main",
            base_sha="1234567890abcdef",
            brief=brief,
            repro_command="python3 -m unittest tests/test_repro.py",
            repro_files={"tests/test_repro.py": "deadbeef"},
            repro_red_exit_code=1,
            repro_red_output_tail="AttributeError: NoneType",
        )
        handoff_r1 = build_handoff_json(
            StageHandoff(from_stage="repro", to_stage="fix", round_num=1, summary="Red verified")
        )
        handoff_r2 = build_handoff_json(
            StageHandoff(
                from_stage="review",
                to_stage="fix",
                round_num=2,
                blocking_reasons=["REVIEW_FINDING [src/svc.py]: extra helper -> inline it"],
                summary="Round 1 blocked",
            )
        )
        hydrated = "### Relevant Code Windows\n#### `src/svc.py`\n```text\n1 | def parse(v): return v.strip()\n```"

        fix_r1 = _build_fix_prompt(
            brief,
            state,
            round_num=1,
            max_rounds=2,
            prev_reasons=[],
            effective_test_cmd="python3 -m unittest discover -s tests",
            allow_repro_edit=False,
            handoff_json=handoff_r1,
            hydrated_context=hydrated,
        )
        fix_r2 = _build_fix_prompt(
            brief,
            state,
            round_num=2,
            max_rounds=2,
            prev_reasons=["REVIEW_FINDING [src/svc.py]: extra helper -> inline it"],
            effective_test_cmd="python3 -m unittest discover -s tests",
            allow_repro_edit=False,
            handoff_json=handoff_r2,
            hydrated_context=hydrated,
        )
        self.assertIn(DYNAMIC_PAYLOAD_SEPARATOR, fix_r1)
        self.assertIn(DYNAMIC_PAYLOAD_SEPARATOR, fix_r2)
        prefix_r1, tail_r1 = split_cache_stable_prompt(fix_r1)
        prefix_r2, tail_r2 = split_cache_stable_prompt(fix_r2)
        self.assertEqual(prefix_r1, FIX_PROMPT)
        self.assertEqual(prefix_r1, prefix_r2)
        self.assertNotIn(state.run_id, prefix_r1)
        self.assertNotIn("Round: 1", prefix_r1)
        self.assertNotIn("tests/test_repro.py", prefix_r1)
        self.assertIn("Round: 1 of 2", tail_r1)
        self.assertIn("Round: 2 of 2", tail_r2)
        self.assertIn(hydrated, tail_r1)
        self.assertIn(handoff_r1, tail_r1)
        self.assertIn(handoff_r2, tail_r2)
        # Verify invariant prefix through hydrated context also matches across rounds
        head_before_handoff_r1 = fix_r1.split("=== STAGE HANDOFF (JSON) ===", 1)[0]
        head_before_handoff_r2 = fix_r2.split("=== STAGE HANDOFF (JSON) ===", 1)[0]
        self.assertEqual(head_before_handoff_r1, head_before_handoff_r2)

        repro_prompt = _build_repro_prompt(brief, state, handoff_json=handoff_r1, hydrated_context=hydrated)
        repro_prefix, repro_tail = split_cache_stable_prompt(repro_prompt)
        self.assertEqual(repro_prefix, REPRO_PROMPT)
        self.assertIn(hydrated, repro_tail)
        self.assertIn(handoff_r1, repro_tail)

        with TempGitRepo() as repo:
            repo.write("src/svc.py", "def parse(v): return v.strip()\n")
            base_sha = repo.commit("chore: init")
            repo.checkout_new("fix/p")
            repo.write("src/svc.py", "def parse(v): return (v or '').strip()\n")
            head_sha = repo.commit("fix: guard None")
            rev_prompt = build_review_prompt(repo.root, base_sha, "fix/p", head_sha, handoff_json=handoff_r1)
            rev_prefix, rev_tail = split_cache_stable_prompt(rev_prompt)
            self.assertEqual(rev_prefix, REVIEW_PROMPT)
            self.assertIn(handoff_r1, rev_tail)


class TestUsageParserAndLedger(unittest.TestCase):
    def test_parse_claude_codex_gemini_and_boat_formats(self) -> None:
        # 1. Claude JSON envelope
        claude_out = json.dumps({
            "type": "result",
            "result": '{"verdict": "SHIP"}',
            "usage": {
                "input_tokens": 120,
                "output_tokens": 450,
                "cache_creation_input_tokens": 3000,
                "cache_read_input_tokens": 500,
            },
            "total_cost_usd": 0.0421,
        })
        u_claude = parse_usage_from_output(
            claude_out, "", prompt_chars=4000, stage="fix", round_num=1, model="claude-opus-5", duration_s=4.2
        )
        self.assertEqual(u_claude.source, "claude_json")
        self.assertFalse(u_claude.estimated)
        self.assertEqual(u_claude.input_tokens, 120)
        self.assertEqual(u_claude.output_tokens, 450)
        self.assertEqual(u_claude.cache_write_tokens, 3000)
        self.assertEqual(u_claude.cache_read_tokens, 500)
        self.assertEqual(u_claude.total_tokens, 4070)
        self.assertAlmostEqual(u_claude.cost_usd or 0.0, 0.0421)

        # 2. Codex JSONL multi-turn events
        codex_out = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "t1"}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 2000, "cached_input_tokens": 1200, "output_tokens": 180}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 500, "cached_input_tokens": 400, "output_tokens": 70}}),
        ])
        u_codex = parse_usage_from_output(
            codex_out, "", prompt_chars=4000, stage="fix", round_num=1, model="gpt-5-codex", duration_s=2.5
        )
        self.assertEqual(u_codex.source, "codex_jsonl")
        self.assertFalse(u_codex.estimated)
        self.assertEqual(u_codex.input_tokens, 2500)
        self.assertEqual(u_codex.output_tokens, 250)
        self.assertEqual(u_codex.cache_read_tokens, 1600)
        self.assertEqual(u_codex.cache_write_tokens, 0)
        self.assertEqual(u_codex.total_tokens, 2750)

        # 3. Gemini CLI stats.models JSON
        gemini_out = json.dumps({
            "response": '{"verdict": "SHIP"}',
            "stats": {
                "models": {
                    "gemini-2.5-pro": {
                        "tokens": {"prompt": 1800, "candidates": 310, "cached": 900, "total": 2110}
                    }
                }
            },
        })
        u_gem = parse_usage_from_output(
            gemini_out, "", prompt_chars=4000, stage="review", round_num=1, model="gemini-2.5-pro", duration_s=3.1
        )
        self.assertEqual(u_gem.source, "gemini_json")
        self.assertFalse(u_gem.estimated)
        self.assertEqual((u_gem.input_tokens, u_gem.output_tokens, u_gem.cache_read_tokens, u_gem.total_tokens), (1800, 310, 900, 2110))

        # 3b. Gemini usageMetadata JSON
        gem_meta = json.dumps({
            "usageMetadata": {
                "promptTokenCount": 900,
                "candidatesTokenCount": 120,
                "cachedContentTokenCount": 300,
                "totalTokenCount": 1020,
            }
        })
        u_gem2 = parse_usage_from_output(
            gem_meta, "", prompt_chars=1000, stage="triage", round_num=0, model="gemini-2.5-pro", duration_s=1.0
        )
        self.assertEqual(u_gem2.source, "gemini_json")
        self.assertEqual((u_gem2.input_tokens, u_gem2.output_tokens, u_gem2.cache_read_tokens, u_gem2.total_tokens), (900, 120, 300, 1020))

        # 4. Boat Chinese stderr summary alongside plain stdout JSON
        boat_err = "总计 8,563 tokens（输入 2 / 输出 2,165 / 缓存写 4,320 / 缓存读 2,076，约 $0.0783）\n"
        u_boat = parse_usage_from_output(
            '{"verdict": "SHIP"}', boat_err, prompt_chars=4000, stage="review", round_num=1, model="claude-opus-5", duration_s=5.0
        )
        self.assertEqual(u_boat.source, "boat_summary")
        self.assertFalse(u_boat.estimated)
        self.assertEqual(
            (u_boat.input_tokens, u_boat.output_tokens, u_boat.cache_write_tokens, u_boat.cache_read_tokens, u_boat.total_tokens),
            (2, 2165, 4320, 2076, 8563),
        )
        self.assertAlmostEqual(u_boat.cost_usd or 0.0, 0.0783)

    def test_malformed_and_corrupt_outputs_fallback_to_estimated_without_raising(self) -> None:
        corrupt_cases = (
            ("{not valid json", "stderr garbage"),
            ('{"usage": {"input_tokens": "bad", "output_tokens": true}, "total_cost_usd": "free"}', ""),
            ('{"usage": {"input_tokens": -10, "output_tokens": -5}, "cost_usd": -1.0}', ""),
            ('{"stats": {"models": {"g": {"tokens": "corrupt"}}}}', ""),
            ("\x00\xff{{{{", "总计 abc tokens（输入 ???）"),
            ("", ""),
        )
        for out_txt, err_txt in corrupt_cases:
            with self.subTest(out=out_txt[:30]):
                u = parse_usage_from_output(
                    out_txt, err_txt, prompt_chars=800, stage="triage", round_num=0, model="custom", duration_s=0.5
                )
                self.assertTrue(u.estimated)
                self.assertEqual(u.source, "estimated")
                self.assertEqual(u.input_tokens, 200)
                self.assertEqual(u.output_tokens, len(out_txt) // 4)
                self.assertEqual(u.total_tokens, 200 + len(out_txt) // 4)
                self.assertIsNone(u.cost_usd)

    def test_usage_ledger_table_and_budget_checks(self) -> None:
        entries = [
            StageUsage(stage="triage", round_num=0, model="gemini-2.5-pro", input_tokens=400, output_tokens=100, total_tokens=500, cost_usd=0.01, source="gemini_json"),
            StageUsage(stage="fix", round_num=1, model="claude-opus-5", input_tokens=100, output_tokens=200, cache_write_tokens=300, cache_read_tokens=400, total_tokens=1000, cost_usd=0.04, source="claude_json"),
        ]
        ledger = UsageLedger(entries)
        self.assertEqual(ledger.total_tokens, 1500)
        self.assertAlmostEqual(ledger.total_cost_usd or 0.0, 0.05)
        self.assertIsNone(ledger.check_budget(max_tokens=1500, before_stage=False))
        self.assertIsNotNone(ledger.check_budget(max_tokens=1500, before_stage=True))
        self.assertIn("BUDGET_EXCEEDED", ledger.check_budget(max_tokens=1400, before_stage=False) or "")
        self.assertIn("BUDGET_EXCEEDED", ledger.check_budget(max_cost_usd=0.04, before_stage=False) or "")

        md = render_usage_table_markdown(entries)
        self.assertIn("| Stage | Model | In | Out | Cache R/W | Total | Est. USD | Source |", md)
        self.assertIn("| triage | gemini-2.5-pro | 400 | 100 | 0 / 0 | 500 | $0.0100 | gemini_json |", md)
        self.assertIn("| fix (r1) | claude-opus-5 | 100 | 200 | 400 / 300 | 1,000 | $0.0400 | claude_json |", md)
        self.assertIn("| **Total** | — | **500** | **300** | **400 / 300** | **1,500** | **$0.0500** | — |", md)


class TestPipelineTokenEfficiencyEndToEnd(unittest.TestCase):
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
            "# Handle None in parse\n\nCalling parse(None) in src/svc.py raises AttributeError instead of returning empty string.\n",
        )
        self.agents = FakeAgentBin(prefix="no-slop-pr-s2-bin-")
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
        triage_stderr: str = "",
        review_responses: list[tuple[str, str]] | None = None,
    ) -> tuple[str, str]:
        log_path = os.path.join(self.agents.path, f"{name}-calls.jsonl")
        counter_path = os.path.join(self.agents.path, f"{name}-rev-idx.txt")
        triage_out = json.dumps({
            "response": json.dumps(_triage_json()),
            "stats": {"models": {"gemini-2.5-pro": {"tokens": {"prompt": 250, "candidates": 50, "cached": 0, "total": 300}}}},
        })
        reviews = review_responses or [
            (
                json.dumps(_review_json("SHIP")),
                "总计 450 tokens（输入 100 / 输出 150 / 缓存写 100 / 缓存读 100，约 $0.0045）\n",
            )
        ]
        script = _write_exec(
            os.path.join(self.agents.path, name),
            f"""
import json, os, sys
prompt = sys.stdin.read()
kind = "triage" if "=== BEGIN CANDIDATE ===" in prompt else "review"
with open({log_path!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"kind": kind, "prompt": prompt}}) + "\\n")
if kind == "triage":
    if {triage_stderr!r}:
        sys.stderr.write({triage_stderr!r})
    sys.stdout.write({triage_out!r})
else:
    idx = 0
    if os.path.exists({counter_path!r}):
        idx = int(open({counter_path!r}, encoding="utf-8").read().strip() or "0")
    reviews = {reviews!r}
    out_s, err_s = reviews[min(idx, len(reviews) - 1)]
    with open({counter_path!r}, "w", encoding="utf-8") as cf:
        cf.write(str(idx + 1))
    if err_s:
        sys.stderr.write(err_s)
    sys.stdout.write(out_s)
""",
        )
        return script, log_path

    def _make_coder(
        self,
        name: str,
        *,
        repro_usage: dict[str, Any] | None = None,
        fix_usage: dict[str, Any] | None = None,
        corrupt_fix_stdout: bool = False,
    ) -> tuple[str, str]:
        log_path = os.path.join(self.agents.path, f"{name}-calls.jsonl")
        repro_cmd = f"{shlex.quote(sys.executable)} -m unittest tests/test_repro.py"
        repro_payload = {
            "reproduced": True,
            "repro_command": repro_cmd,
            "repro_files": ["tests/test_repro.py"],
            "summary": "repro fails on None",
            "reason_if_not": "",
        }
        repro_envelope = (
            json.dumps({"type": "result", "result": json.dumps(repro_payload), **repro_usage})
            if repro_usage is not None
            else json.dumps(repro_payload)
        )
        if corrupt_fix_stdout:
            fix_out = "not-json-at-all {{broken usage output\nFixed parse(None) cleanly.\n"
        elif fix_usage is not None:
            fix_out = json.dumps({
                "type": "result",
                "result": json.dumps({"summary": "Fixed parse(None).", "files_changed": ["src/svc.py"]}),
                **fix_usage,
            })
        else:
            fix_out = json.dumps({"summary": "Fixed parse(None).", "files_changed": ["src/svc.py"]})

        script = _write_exec(
            os.path.join(self.agents.path, name),
            f"""
import json, os, sys
prompt = sys.stdin.read()
mode = "repro" if "reproduction-only engineering session" in prompt else "fix"
with open({log_path!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"mode": mode, "prompt": prompt}}) + "\\n")
if mode == "repro":
    with open("tests/test_repro.py", "w", encoding="utf-8") as fh:
        fh.write("import unittest\\nfrom src.svc import parse\\nclass T(unittest.TestCase):\\n    def test_none(self):\\n        self.assertEqual(parse(None), '')\\n")
    sys.stdout.write({repro_envelope!r})
else:
    with open("src/svc.py", "w", encoding="utf-8") as fh:
        fh.write("def parse(v):\\n    return (v or '').strip()\\n")
    sys.stdout.write({fix_out!r})
""",
        )
        return script, log_path

    def test_end_to_end_hydration_handoffs_prefix_invariance_usage_and_local_footer(self) -> None:
        reviewer, rev_log = self._make_reviewer(
            "rev-e2e",
            review_responses=[
                (json.dumps(_review_json("FIX_FIRST")), "总计 450 tokens（输入 100 / 输出 150 / 缓存写 100 / 缓存读 100，约 $0.0045）\n"),
                (json.dumps(_review_json("SHIP")), "总计 320 tokens（输入 50 / 输出 120 / 缓存写 0 / 缓存读 150，约 $0.0021）\n"),
            ],
        )
        coder, cod_log = self._make_coder(
            "cod-e2e",
            repro_usage={"usage": {"input_tokens": 180, "output_tokens": 120, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 0}, "total_cost_usd": 0.008},
            corrupt_fix_stdout=True,  # VAL-41-12: corrupt stdout falls back to estimated=True without crash!
        )
        sdir = os.path.join(self.repo.external_dir, "s-e2e")
        code, out, err = self._run_cli(
            "--brief", self.brief_path,
            "--max-rounds", "2",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code, 0, out + err)
        payload = json.loads(out)
        st = payload["state"]
        self.assertEqual(st["phase"], "completed")

        # 1. Hydration persisted and fed into Triage, Repro, and Fix prompts
        self.assertTrue(os.path.isfile(os.path.join(sdir, "hydrated-context.md")))
        self.assertIn("src/svc.py", st["hydration_stats"]["files_included"])
        self.assertIn("tests/test_svc.py", st["hydration_stats"]["related_tests"])

        rev_calls = self._read_jsonl(rev_log)
        cod_calls = self._read_jsonl(cod_log)
        triage_prompt = next(c["prompt"] for c in rev_calls if c["kind"] == "triage")
        repro_prompt = next(c["prompt"] for c in cod_calls if c["mode"] == "repro")
        fix_prompts = [c["prompt"] for c in cod_calls if c["mode"] == "fix"]
        self.assertEqual(len(fix_prompts), 2)
        self.assertIn("pre-hydrated repository context", triage_prompt)
        self.assertIn("PRE-HYDRATED REPOSITORY CONTEXT", repro_prompt)
        self.assertIn("PRE-HYDRATED REPOSITORY CONTEXT", fix_prompts[0])

        # 2. Handoff JSONs persisted & <= 1536 bytes each
        for slug in ("triage-to-repro", "repro-to-fix", "fix-round-1-to-review", "review-round-1-to-fix", "fix-round-2-to-review"):
            hp = os.path.join(sdir, "handoffs", f"{slug}.json")
            self.assertTrue(os.path.isfile(hp), f"Missing handoff {slug}")
            with open(hp, encoding="utf-8") as hfh:
                raw_h = hfh.read().strip()
            self.assertLessEqual(len(raw_h.encode("utf-8")), DEFAULT_HANDOFF_MAX_BYTES)
            self.assertIsInstance(json.loads(raw_h), dict)

        # 3. Round 1 and Round 2 Fix prompts have byte-for-byte identical static prefix
        p1, _ = split_cache_stable_prompt(fix_prompts[0])
        p2, _ = split_cache_stable_prompt(fix_prompts[1])
        self.assertEqual(p1, FIX_PROMPT)
        self.assertEqual(p1, p2)

        # 4. Usage ledger recorded ALL stages (triage, repro, fix r1, review r1, fix r2, review r2)
        ledger = st["usage_ledger"]
        self.assertEqual([(u["stage"], u["round_num"]) for u in ledger], [
            ("triage", 0), ("repro", 0), ("fix", 1), ("review", 1), ("fix", 2), ("review", 2)
        ])
        self.assertEqual(ledger[0]["source"], "gemini_json")
        self.assertEqual(ledger[1]["source"], "claude_json")
        self.assertEqual(ledger[2]["source"], "estimated")
        self.assertTrue(ledger[2]["estimated"])
        self.assertEqual(ledger[3]["source"], "boat_summary")
        self.assertEqual(payload["usage_summary"]["stage_count"], 6)
        self.assertTrue(payload["usage_summary"]["has_estimated"])

        # 5. Usage table appears ONLY below local-only footer marker in pr-draft.md
        with open(st["pr_draft_path"], encoding="utf-8") as dfh:
            draft = dfh.read()
        fence = "<!-- LOCAL-ONLY WORKSPACE FOOTER"
        self.assertIn(fence, draft)
        above, below = draft.split(fence, 1)
        self.assertNotIn("| Stage | Model |", above)
        self.assertNotIn("Est. USD", above)
        self.assertIn("| Stage | Model | In | Out | Cache R/W | Total | Est. USD | Source |", below)
        self.assertIn("| **Total** |", below)

    def test_no_hydrate_dry_run_and_flag_validation(self) -> None:
        reviewer, rev_log = self._make_reviewer("rev-nh")
        coder, cod_log = self._make_coder("cod-nh")
        sdir_dry = os.path.join(self.repo.external_dir, "s-dry-s2")

        code_d, out_d, err_d = self._run_cli(
            "--brief", self.brief_path,
            "--no-hydrate", "--max-tokens", "5000", "--max-cost-usd", "0.5",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_dry, "--dry-run", "--json",
        )
        self.assertEqual(code_d, 0, err_d)
        plan = json.loads(out_d)
        self.assertEqual(plan["hydrate_max_bytes"], 0)
        self.assertEqual(plan["max_tokens"], 5000)
        self.assertAlmostEqual(plan["max_cost_usd"], 0.5)

        # Invalid combinations exit 2
        for bad_flags in (
            ("--no-hydrate", "--hydrate-max-bytes", "100"),
            ("--hydrate-max-bytes", "-1"),
            ("--max-tokens", "0"),
            ("--max-cost-usd", "0"),
            ("--max-cost-usd", "-0.1"),
        ):
            with self.subTest(bad_flags=bad_flags):
                code_b, _, _ = self._run_cli(
                    "--brief", self.brief_path, *bad_flags,
                    "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
                    "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
                    "--state-dir", os.path.join(self.repo.external_dir, "s-bad"), "--dry-run",
                )
                self.assertEqual(code_b, 2)

        # Actual run with --no-hydrate omits pre-hydrated context from prompts and prints usage table in human output
        sdir_nh = os.path.join(self.repo.external_dir, "s-no-hydrate")
        code_nh, out_nh, err_nh = self._run_cli(
            "--brief", self.brief_path, "--no-hydrate",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir_nh,
        )
        self.assertEqual(code_nh, 0, out_nh + err_nh)
        self.assertIn("| Stage | Model | In | Out | Cache R/W | Total | Est. USD | Source |", out_nh)
        self.assertFalse(os.path.exists(os.path.join(sdir_nh, "hydrated-context.md")))
        for call in self._read_jsonl(rev_log) + self._read_jsonl(cod_log):
            self.assertNotIn("PRE-HYDRATED REPOSITORY CONTEXT", call["prompt"])
            self.assertNotIn("pre-hydrated repository context", call["prompt"])

    def test_budget_hard_stop_max_tokens_and_resumable_override_without_rerunning_triage_repro(self) -> None:
        reviewer, rev_log = self._make_reviewer("rev-tok")
        coder, cod_log = self._make_coder(
            "cod-tok",
            repro_usage={"usage": {"input_tokens": 250, "output_tokens": 150, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}, "total_cost_usd": 0.01},
            fix_usage={"usage": {"input_tokens": 200, "output_tokens": 100, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}, "total_cost_usd": 0.01},
        )
        sdir = os.path.join(self.repo.external_dir, "s-budget-tok")

        # Triage=300 + Repro=400 = 700 > max_tokens=500 -> stops right after Repro!
        code1, out1, err1 = self._run_cli(
            "--brief", self.brief_path,
            "--max-tokens", "500",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code1, 1, err1)
        st1 = json.loads(out1)["state"]
        self.assertEqual(st1["phase"], "escalated")
        self.assertEqual(st1["last_completed_phase"], "reproduced")
        self.assertTrue(st1["stop_reason"].startswith("BUDGET_EXCEEDED"))
        self.assertEqual(st1["run_options"]["max_tokens"], 500)
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_log)], ["triage"])
        self.assertEqual([c["mode"] for c in self._read_jsonl(cod_log)], ["repro"])

        # Re-resume WITHOUT raising budget -> stops immediately BEFORE calling any LLM!
        out2, err2 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
            code2 = main(["run", "--resume", sdir, "--json"])
        self.assertEqual(code2, 1, err2.getvalue())
        st2 = json.loads(out2.getvalue())["state"]
        self.assertEqual(st2["phase"], "escalated")
        self.assertTrue(st2["stop_reason"].startswith("BUDGET_EXCEEDED"))
        # Zero additional LLM calls!
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_log)], ["triage"])
        self.assertEqual([c["mode"] for c in self._read_jsonl(cod_log)], ["repro"])

        # Re-resume WITH higher --max-tokens -> skips Triage & Repro and completes cleanly!
        out3, err3 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out3), contextlib.redirect_stderr(err3):
            code3 = main(["run", "--resume", sdir, "--max-tokens", "5000", "--json"])
        self.assertEqual(code3, 0, out3.getvalue() + err3.getvalue())
        st3 = json.loads(out3.getvalue())["state"]
        self.assertEqual(st3["phase"], "completed")
        self.assertEqual(st3["run_options"]["max_tokens"], 5000)
        # Triage and Repro were NEVER re-run (still 1 each), Fix + Review ran once each!
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_log)], ["triage", "review"])
        self.assertEqual([c["mode"] for c in self._read_jsonl(cod_log)], ["repro", "fix"])

    def test_budget_hard_stop_max_cost_usd_at_triage_and_resumable_override(self) -> None:
        reviewer, rev_log = self._make_reviewer(
            "rev-usd",
            triage_stderr="总计 300 tokens（输入 200 / 输出 100 / 缓存写 0 / 缓存读 0，约 $0.0500）\n",
        )
        # Triage returns plain JSON (without gemini stats) so Boat stderr $0.05 is parsed
        triage_only_rev = _write_exec(
            os.path.join(self.agents.path, "rev-usd-plain"),
            f"""
import json, os, sys
prompt = sys.stdin.read()
kind = "triage" if "=== BEGIN CANDIDATE ===" in prompt else "review"
with open({rev_log!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"kind": kind}}) + "\\n")
if kind == "triage":
    sys.stderr.write("总计 300 tokens（输入 200 / 输出 100 / 缓存写 0 / 缓存读 0，约 $0.0500）\\n")
    sys.stdout.write(json.dumps({_triage_json()!r}))
else:
    sys.stderr.write("总计 300 tokens（输入 200 / 输出 100 / 缓存写 0 / 缓存读 0，约 $0.0200）\\n")
    sys.stdout.write(json.dumps({_review_json("SHIP")!r}))
""",
        )
        coder, cod_log = self._make_coder(
            "cod-usd",
            repro_usage={"usage": {"input_tokens": 100, "output_tokens": 50, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}, "total_cost_usd": 0.02},
            fix_usage={"usage": {"input_tokens": 100, "output_tokens": 50, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}, "total_cost_usd": 0.02},
        )
        sdir = os.path.join(self.repo.external_dir, "s-budget-usd")

        # Triage costs $0.05 > max_cost_usd=0.02 -> stops right after Triage before creating worktree!
        code1, out1, err1 = self._run_cli(
            "--brief", self.brief_path,
            "--max-cost-usd", "0.02",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(triage_only_rev), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code1, 1, err1)
        st1 = json.loads(out1)["state"]
        self.assertEqual(st1["phase"], "escalated")
        self.assertEqual(st1["last_completed_phase"], "triaged")
        self.assertTrue(st1["stop_reason"].startswith("BUDGET_EXCEEDED"))
        self.assertIsNone(st1["worktree_path"])
        self.assertEqual(self._read_jsonl(cod_log), [])

        # Resume with unchanged budget -> stops immediately with 0 extra LLM calls
        out2, err2 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
            code2 = main(["run", "--resume", sdir, "--json"])
        self.assertEqual(code2, 1, err2.getvalue())
        self.assertEqual(len(self._read_jsonl(rev_log)), 1)
        self.assertEqual(self._read_jsonl(cod_log), [])

        # Resume with --max-cost-usd 1.00 -> skips Triage, completes cleanly!
        out3, err3 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out3), contextlib.redirect_stderr(err3):
            code3 = main(["run", "--resume", sdir, "--max-cost-usd", "1.0", "--json"])
        self.assertEqual(code3, 0, out3.getvalue() + err3.getvalue())
        self.assertEqual(json.loads(out3.getvalue())["state"]["phase"], "completed")
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_log)], ["triage", "review"])
        self.assertEqual([c["mode"] for c in self._read_jsonl(cod_log)], ["repro", "fix"])

    def test_budget_hard_stop_after_fix_skips_review_and_resumes_cleanly(self) -> None:
        reviewer, rev_log = self._make_reviewer("rev-postfix")
        coder, cod_log = self._make_coder(
            "cod-postfix",
            repro_usage={"usage": {"input_tokens": 100, "output_tokens": 50, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}, "total_cost_usd": 0.005},
            fix_usage={"usage": {"input_tokens": 400, "output_tokens": 200, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}, "total_cost_usd": 0.02},
        )
        sdir = os.path.join(self.repo.external_dir, "s-budget-postfix")

        # Triage=300 + Repro=150 = 450 (<= 600), then Fix=600 -> total 1050 > 600 -> stops BEFORE Review!
        code1, out1, err1 = self._run_cli(
            "--brief", self.brief_path,
            "--max-tokens", "600",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code1, 1, err1)
        st1 = json.loads(out1)["state"]
        self.assertEqual(st1["phase"], "escalated")
        self.assertEqual(st1["last_completed_phase"], "fixing")
        self.assertTrue(st1["stop_reason"].startswith("BUDGET_EXCEEDED"))
        # Review was NOT called!
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_log)], ["triage"])
        self.assertEqual([c["mode"] for c in self._read_jsonl(cod_log)], ["repro", "fix"])

        # Resume with higher budget -> skips Triage & Repro, completes cleanly!
        out2, err2 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
            code2 = main(["run", "--resume", sdir, "--max-tokens", "10000", "--json"])
        self.assertEqual(code2, 0, out2.getvalue() + err2.getvalue())
        self.assertEqual(json.loads(out2.getvalue())["state"]["phase"], "completed")
        self.assertEqual([c["kind"] for c in self._read_jsonl(rev_log)], ["triage", "review"])
        self.assertEqual([c["mode"] for c in self._read_jsonl(cod_log)], ["repro", "fix", "fix"])

    def test_budget_hard_stop_after_verified_review_finalizes_with_zero_llm_calls_on_resume(self) -> None:
        reviewer, rev_log = self._make_reviewer("rev-postrev")
        coder, cod_log = self._make_coder(
            "cod-postrev",
            repro_usage={"usage": {"input_tokens": 100, "output_tokens": 50, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}, "total_cost_usd": 0.005},
            fix_usage={"usage": {"input_tokens": 100, "output_tokens": 50, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}, "total_cost_usd": 0.005},
        )
        sdir = os.path.join(self.repo.external_dir, "s-budget-verified")

        # Triage=300 + Repro=150 + Fix=150 = 600 (<= 900), Review=450 -> total 1050 > 900 -> stops at verified!
        code1, out1, err1 = self._run_cli(
            "--brief", self.brief_path,
            "--max-tokens", "900",
            "--coder-agent", "custom", "--coder-cmd", shlex.quote(coder), "--coder-model", "claude-opus-5",
            "--reviewer-agent", "custom", "--reviewer-cmd", shlex.quote(reviewer), "--reviewer-model", "gemini-2.5-pro",
            "--state-dir", sdir, "--json",
        )
        self.assertEqual(code1, 1, err1)
        st1 = json.loads(out1)["state"]
        self.assertEqual(st1["phase"], "escalated")
        self.assertEqual(st1["last_completed_phase"], "verified")
        self.assertTrue(st1["stop_reason"].startswith("BUDGET_EXCEEDED"))
        rev_before = len(self._read_jsonl(rev_log))
        cod_before = len(self._read_jsonl(cod_log))

        # Resume with higher budget -> finalizes pr-draft.md with ZERO additional LLM calls!
        out2, err2 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
            code2 = main(["run", "--resume", sdir, "--max-tokens", "2000", "--json"])
        self.assertEqual(code2, 0, out2.getvalue() + err2.getvalue())
        st2 = json.loads(out2.getvalue())["state"]
        self.assertEqual(st2["phase"], "completed")
        self.assertTrue(os.path.isfile(st2["pr_draft_path"]))
        self.assertEqual(len(self._read_jsonl(rev_log)), rev_before)
        self.assertEqual(len(self._read_jsonl(cod_log)), cod_before)

    def test_max_rounds_escalated_checkpoint_remains_unresumable(self) -> None:
        state = RunState(
            run_id="20261231-000002-max-rounds-abc123",
            repo_root=self.repo.root,
            base_ref="main",
            base_sha=self.base_sha,
            brief=TaskBrief(source="brief", trust="trusted", title="t", body="b"),
            phase="escalated",
            stop_reason="MAX_ROUNDS_EXCEEDED",
        )
        with self.assertRaises(PipelineError):
            validate_resumable_state(state)


if __name__ == "__main__":
    unittest.main()
