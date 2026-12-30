"""Unit tests for objective `no-slop-pr check` rules (true positives & true negatives)."""

from __future__ import annotations

import unittest

from tests.helpers import TempGitRepo

from no_slop_pr.checks import classify_file, run_check
from no_slop_pr.config import build_config, parse_minimal_yaml, profile_defaults

# Synthetic test payloads built via concatenation so this test file itself stays clean under self-checks.
SYNTH_LOCAL_MAC = "/Users" + "/devuser/workspace/project/app.py"
SYNTH_LOCAL_LINUX = "/home" + "/devuser/src/app.py"
SYNTH_LOCAL_WIN = "C:\\" + "Users\\devuser\\repo\\app.py"
SYNTH_GH_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
SYNTH_SK_TOKEN = "sk-proj-" + "1234567890abcdefghij123456"
SYNTH_AWS_KEY = "AKIA" + "1234567890ABCDEF"
SYNTH_AI_TRAILER = "Co-Authored-" + "By: ExampleClaude <noreply@anthropic.com>"
SYNTH_GEN_FOOTER = "Generated " + "with Claude Code"
SYNTH_PY_SLEEP = "time." + "sleep(0.25)"
SYNTH_GO_SLEEP = "time." + "Sleep(200 * time.Millisecond)"
SYNTH_ASYNC_SLEEP = "asyncio." + "sleep(0.1)"
SYNTH_ASYNC_YIELD = "asyncio." + "sleep(0)"
SYNTH_JS_SLEEP = "await new " + "Promise((r) => set" + "Timeout(r, 100));"
SYNTH_PW_WAIT = "await page.wait" + "ForTimeout(500);"
SYNTH_JS_SKIP = "test." + "skip('handles edge', () => {"
SYNTH_JS_ONLY = "it." + "only('focuses one', () => {"
SYNTH_PY_SKIP = "@pytest." + "mark.skip(reason='flaky')"
SYNTH_GO_SKIP = "t." + "Skip(\"skipping for now\")"
SYNTH_RS_IGNORE = "#[" + "ignore]"


def _codes(result) -> set[str]:
    return {f.code for f in result.errors}


class TestFileClassification(unittest.TestCase):
    def test_classify_prod_test_and_doc_files(self) -> None:
        self.assertEqual(classify_file("src/parser.py"), "prod")
        self.assertEqual(classify_file("requirements.txt"), "prod")
        self.assertEqual(classify_file("CMakeLists.txt"), "prod")
        self.assertEqual(classify_file("tests/test_parser.py"), "test")
        self.assertEqual(classify_file("pkg/foo_test.go"), "test")
        self.assertEqual(classify_file("web/src/app.spec.ts"), "test")
        self.assertEqual(classify_file("src/__tests__/util.ts"), "test")
        self.assertEqual(classify_file("tests/registry.md"), "test")
        self.assertEqual(classify_file("README.md"), "doc")
        self.assertEqual(classify_file("docs/guide.mdx"), "doc")
        self.assertEqual(classify_file("docs/architecture.rst"), "doc")


class TestBudgetsAndWorktree(unittest.TestCase):
    def _seed_repo(self, repo: TempGitRepo) -> None:
        repo.write("src/app.py", "def add(a, b):\n    return a + b\n")
        repo.write("tests/test_app.py", "from src.app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n")
        repo.commit("chore: init")
        repo.checkout_new("fix/sample")

    def test_clean_small_fix_passes_oss_pr(self) -> None:
        with TempGitRepo() as repo:
            self._seed_repo(repo)
            repo.write("src/app.py", "def add(a, b):\n    return int(a) + int(b)\n")
            repo.write(
                "tests/test_app.py",
                "from src.app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n    assert add('1', '2') == 3\n",
            )
            repo.commit("fix: coerce numeric inputs")

            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertTrue(res.passed, res.findings)
            self.assertEqual(res.metrics.prod_files, ["src/app.py"])
            self.assertEqual(res.metrics.test_files, ["tests/test_app.py"])

    def test_prod_budget_exceeded_fails_oss_pr_but_passes_internal_dev(self) -> None:
        with TempGitRepo() as repo:
            self._seed_repo(repo)
            extra = "\n".join(f"x_{i} = {i}" for i in range(45)) + "\n"
            repo.write("src/app.py", "def add(a, b):\n    return a + b\n" + extra)
            repo.commit("feat: large change")

            oss_res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertFalse(oss_res.passed)
            self.assertIn("PROD_NET_BUDGET_EXCEEDED", _codes(oss_res))

            dev_res = run_check(repo.root, profile_defaults("internal-dev"))
            self.assertTrue(dev_res.passed, dev_res.findings)

    def test_negative_net_prod_cleanup_passes(self) -> None:
        with TempGitRepo() as repo:
            bloated = "\n".join(f"def helper_{i}(): return {i}" for i in range(20)) + "\n"
            repo.write("src/app.py", bloated)
            repo.commit("chore: init")
            repo.checkout_new("fix/simplify")

            repo.write("src/app.py", "def helper_0(): return 0\n")
            repo.commit("fix: drop duplicate helpers")

            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertTrue(res.passed, res.findings)
            self.assertLess(res.metrics.prod_net, 0)

    def test_doc_changes_blocked_in_oss_pr_and_allowed_in_internal_dev(self) -> None:
        with TempGitRepo() as repo:
            self._seed_repo(repo)
            repo.write("src/app.py", "def add(a, b):\n    return a + b + 0\n")
            repo.write("README.md", "# Docs\nUpdated.\n")
            repo.commit("fix: touch readme")

            oss_res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertFalse(oss_res.passed)
            self.assertIn("UNALLOWED_DOC_CHANGES", _codes(oss_res))

            dev_res = run_check(repo.root, profile_defaults("internal-dev"))
            self.assertTrue(dev_res.passed, dev_res.findings)

            limited_doc_cfg = build_config(
                parse_minimal_yaml("profile: oss-pr\nbudget:\n  allow_doc_changes: true\n  max_doc_files: 1\n")
            )
            ok_res = run_check(repo.root, limited_doc_cfg)
            self.assertTrue(ok_res.passed, ok_res.findings)

            repo.write("docs/extra.md", "# Extra\n")
            repo.commit("docs: second doc")
            over_res = run_check(repo.root, limited_doc_cfg)
            self.assertFalse(over_res.passed)
            self.assertIn("DOC_FILE_BUDGET_EXCEEDED", _codes(over_res))

    def test_binary_file_and_zero_prod_files(self) -> None:
        with TempGitRepo() as repo:
            self._seed_repo(repo)
            repo.write_bytes("assets/blob.bin", b"\x00\x01\x02\xff\xfe\xfd")
            repo.commit("chore: add binary")

            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertFalse(res.passed)
            self.assertIn("BINARY_FILES_IN_DIFF", _codes(res))
            self.assertIn("ZERO_PROD_FILES", _codes(res))

            dev_cfg = build_config(
                parse_minimal_yaml("profile: internal-dev\nbudget:\n  allow_binary_files: true\n")
            )
            dev_res = run_check(repo.root, dev_cfg)
            self.assertTrue(dev_res.passed, dev_res.findings)
            self.assertEqual([w.code for w in dev_res.warnings], ["ZERO_PROD_FILES"])

    def test_dirty_tracked_worktree_blocked_unless_allow_dirty(self) -> None:
        with TempGitRepo() as repo:
            self._seed_repo(repo)
            repo.write("src/app.py", "def add(a, b):\n    return int(a) + int(b)\n")
            repo.commit("fix: add coercion")
            # Uncommitted edit to tracked file
            repo.write("src/app.py", "def add(a, b):\n    return float(a) + float(b)\n")

            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertFalse(res.passed)
            self.assertIn("DIRTY_TRACKED_WORKTREE", _codes(res))

            allowed = run_check(repo.root, profile_defaults("oss-pr"), allow_dirty=True)
            self.assertTrue(allowed.passed, allowed.findings)


class TestWeakenedTests(unittest.TestCase):
    def _setup(self, repo: TempGitRepo, test_path: str, test_body: str) -> None:
        repo.write("src/calc.py", "def compute(x):\n    return x * 2\n")
        repo.write(test_path, test_body)
        repo.commit("chore: base")
        repo.checkout_new("fix/test-case")
        repo.write("src/calc.py", "def compute(x):\n    return (x or 0) * 2\n")

    def test_deleted_python_assert_is_caught(self) -> None:
        with TempGitRepo() as repo:
            self._setup(
                repo,
                "tests/test_calc.py",
                "from src.calc import compute\n\ndef test_compute():\n    assert compute(2) == 4\n    assert compute(3) == 6\n",
            )
            repo.write(
                "tests/test_calc.py",
                "from src.calc import compute\n\ndef test_compute():\n    assert compute(2) == 4\n",
            )
            repo.commit("fix: remove failing assertion")

            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertFalse(res.passed)
            self.assertIn("WEAKENED_EXISTING_TEST", _codes(res))

    def test_commented_out_js_expect_is_caught(self) -> None:
        with TempGitRepo() as repo:
            self._setup(
                repo,
                "tests/calc.spec.ts",
                "test('works', () => {\n  expect(compute(2)).toBe(4);\n  expect(compute(0)).toBe(0);\n});\n",
            )
            repo.write(
                "tests/calc.spec.ts",
                "test('works', () => {\n  expect(compute(2)).toBe(4);\n  // expect(compute(0)).toBe(0);\n});\n",
            )
            repo.commit("fix: comment out expect")

            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertFalse(res.passed)
            self.assertIn("WEAKENED_EXISTING_TEST", _codes(res))

    def test_strict_to_weak_assertion_downgrade_is_caught(self) -> None:
        with TempGitRepo() as repo:
            self._setup(
                repo,
                "tests/calc.spec.ts",
                "test('works', () => {\n  expect(compute(2)).toBe(4);\n});\n",
            )
            repo.write(
                "tests/calc.spec.ts",
                "test('works', () => {\n  expect(compute(2)).toBeDefined();\n});\n",
            )
            repo.commit("fix: weaken assertion to toBeDefined")

            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertFalse(res.passed)
            self.assertIn("WEAKENED_EXISTING_TEST", _codes(res))

    def test_skip_and_only_directives_across_languages_are_caught(self) -> None:
        cases = [
            ("tests/a.spec.ts", "test('handles edge', () => {\n  expect(1).toBe(1);\n});\n", f"{SYNTH_JS_SKIP}\n  expect(1).toBe(1);\n}});\n"),
            ("tests/b.spec.ts", "it('focuses one', () => {\n  expect(1).toBe(1);\n});\n", f"{SYNTH_JS_ONLY}\n  expect(1).toBe(1);\n}});\n"),
            ("tests/test_py.py", "def test_one():\n    assert 1 == 1\n", f"{SYNTH_PY_SKIP}\ndef test_one():\n    assert 1 == 1\n"),
            ("pkg/calc_test.go", "func TestCalc(t *testing.T) {\n\tassert.Equal(t, 1, 1)\n}\n", f"func TestCalc(t *testing.T) {{\n\t{SYNTH_GO_SKIP}\n\tassert.Equal(t, 1, 1)\n}}\n"),
            ("tests/calc_test.rs", "#[test]\nfn works() {\n    assert_eq!(1, 1);\n}\n", f"#[test]\n{SYNTH_RS_IGNORE}\nfn works() {{\n    assert_eq!(1, 1);\n}}\n"),
        ]
        for path, before, after in cases:
            with self.subTest(path=path):
                with TempGitRepo() as repo:
                    self._setup(repo, path, before)
                    repo.write(path, after)
                    repo.commit("fix: skip test")
                    res = run_check(repo.root, profile_defaults("oss-pr"))
                    self.assertFalse(res.passed)
                    self.assertIn("TEST_SKIP_OR_ONLY_ADDED", _codes(res))

    def test_pure_assertion_refactor_and_verbatim_move_are_safe(self) -> None:
        with TempGitRepo() as repo:
            self._setup(
                repo,
                "tests/calc.spec.ts",
                (
                    "test('pair', () => {\n"
                    "  const res = computePair(2);\n"
                    "  expect(res.a).toBe(2);\n"
                    "  expect(res.b).toBe(4);\n"
                    "});\n"
                    "test('moved', () => {\n"
                    "  expect(compute(3)).toBe(6);\n"
                    "});\n"
                ),
            )
            repo.write(
                "tests/calc.spec.ts",
                (
                    "test('moved', () => {\n"
                    "  expect(compute(3)).toBe(6);\n"
                    "});\n"
                    "test('pair', () => {\n"
                    "  const res = computePair(2);\n"
                    "  expect(res).toEqual({ a: 2, b: 4 });\n"
                    "});\n"
                ),
            )
            repo.commit("fix: refactor assertion cleanly")

            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertTrue(res.passed, res.findings)

    def test_deleting_assertion_while_adding_unrelated_test_is_still_caught(self) -> None:
        with TempGitRepo() as repo:
            self._setup(
                repo,
                "tests/test_calc.py",
                (
                    "from src.calc import compute\n\n"
                    "def test_existing():\n"
                    "    assert compute(2) == 4\n"
                    "    assert compute(3) == 6\n"
                ),
            )
            repo.write(
                "tests/test_calc.py",
                (
                    "from src.calc import compute\n\n"
                    "def test_existing():\n"
                    "    assert compute(2) == 4\n\n"
                    "def test_brand_new():\n"
                    "    assert compute(5) == 10\n"
                ),
            )
            repo.commit("fix: quietly drop old assert and add unrelated test")

            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertFalse(res.passed)
            self.assertIn("WEAKENED_EXISTING_TEST", _codes(res))

    def test_deleting_entire_test_file_with_assertions_is_caught(self) -> None:
        with TempGitRepo() as repo:
            self._setup(
                repo,
                "tests/test_calc.py",
                "from src.calc import compute\n\ndef test_existing():\n    assert compute(2) == 4\n",
            )
            repo.delete("tests/test_calc.py")
            repo.commit("chore: delete failing test file")

            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertFalse(res.passed)
            self.assertIn("WEAKENED_EXISTING_TEST", _codes(res))


class TestFlakySleepsAndLeakScans(unittest.TestCase):
    def _seed(self, repo: TempGitRepo) -> None:
        repo.write("src/worker.py", "def run():\n    return True\n")
        repo.commit("chore: init")
        repo.checkout_new("fix/worker")
        repo.write("src/worker.py", "def run():\n    return bool(1)\n")

    def test_flaky_sleeps_caught_in_tests_and_allowed_with_fake_timers(self) -> None:
        snippets = [
            ("tests/test_py.py", f"def test_w():\n    {SYNTH_PY_SLEEP}\n    assert True\n"),
            ("tests/test_async.py", f"async def test_w():\n    await {SYNTH_ASYNC_SLEEP}\n    assert True\n"),
            ("pkg/worker_test.go", f"func TestW(t *testing.T) {{\n\t{SYNTH_GO_SLEEP}\n}}\n"),
            ("tests/worker.spec.ts", f"test('w', async () => {{\n  {SYNTH_JS_SLEEP}\n  expect(1).toBe(1);\n}});\n"),
            ("tests/pw.spec.ts", f"test('w', async () => {{\n  {SYNTH_PW_WAIT}\n  expect(1).toBe(1);\n}});\n"),
        ]
        for path, body in snippets:
            with self.subTest(path=path):
                with TempGitRepo() as repo:
                    self._seed(repo)
                    repo.write(path, body)
                    repo.commit("test: add timing wait")

                    res = run_check(repo.root, profile_defaults("oss-pr"))
                    self.assertFalse(res.passed)
                    self.assertIn("FLAKY_SLEEP_IN_TEST", _codes(res))

                    with_flag = run_check(
                        repo.root, profile_defaults("oss-pr"), fake_timers=True
                    )
                    self.assertTrue(with_flag.passed, with_flag.findings)

    def test_asyncio_zero_yield_and_fake_timers_context_pass(self) -> None:
        with TempGitRepo() as repo:
            self._seed(repo)
            repo.write(
                "tests/test_async.py",
                f"async def test_yield():\n    await {SYNTH_ASYNC_YIELD}\n    assert True\n",
            )
            repo.write(
                "tests/timer.spec.ts",
                f"test('t', async () => {{\n  vi.useFakeTimers();\n  {SYNTH_JS_SLEEP}\n}});\n",
            )
            repo.commit("test: deterministic waits")

            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertTrue(res.passed, res.findings)

    def test_local_paths_secrets_ai_trailers_and_draft_scanning(self) -> None:
        with TempGitRepo() as repo:
            self._seed(repo)
            repo.write(
                "src/worker.py",
                f"PATH = '{SYNTH_LOCAL_MAC}'\nTOKEN = '{SYNTH_GH_TOKEN}'\n",
            )
            repo.commit(f"fix: update worker\n\n{SYNTH_AI_TRAILER}")

            draft = repo.write_external(
                "pr-draft.md",
                (
                    f"Tested locally at {SYNTH_LOCAL_LINUX} and {SYNTH_LOCAL_WIN}\n"
                    f"Key: {SYNTH_SK_TOKEN} / {SYNTH_AWS_KEY}\n"
                    f"Internal codename: PROJECT_NEBULA\n"
                    f"{SYNTH_GEN_FOOTER}\n"
                ),
            )
            cfg = build_config(
                parse_minimal_yaml(
                    "profile: oss-pr\nchecks:\n  extra_blocked_patterns:\n    - 'PROJECT_NEBULA'\n"
                )
            )
            res = run_check(repo.root, cfg, draft_paths=[draft])
            self.assertFalse(res.passed)
            codes = _codes(res)
            self.assertIn("LOCAL_PATH_LEAK", codes)
            self.assertIn("SECRET_LEAK", codes)
            self.assertIn("FORBIDDEN_AI_TRAILER", codes)
            self.assertIn("BLOCKED_PATTERN_MATCH", codes)
            self.assertEqual(res.draft_files_checked, [draft])


if __name__ == "__main__":
    unittest.main()
