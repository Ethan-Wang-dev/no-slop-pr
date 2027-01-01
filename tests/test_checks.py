"""Unit tests for objective `no-slop-pr check` rules and review regression fixes."""

from __future__ import annotations

import os
import unittest

from tests.helpers import TempGitRepo

from no_slop_pr.checks import classify_file, run_check
from no_slop_pr.config import apply_tier_budget, build_config, load_config, parse_minimal_yaml, profile_defaults
from no_slop_pr.git_ops import GitError

# Synthetic test payloads built via concatenation so this file itself stays clean under self-checks.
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


def _err_codes(result) -> set[str]:
    return {f.code for f in result.errors}


def _warn_codes(result) -> set[str]:
    return {f.code for f in result.warnings}


class TestFileClassification(unittest.TestCase):
    def test_classify_prod_test_doc_and_meta_files(self) -> None:
        self.assertEqual(classify_file("src/parser.py"), "prod")
        self.assertEqual(classify_file("src/fixtures/seed.py"), "prod")
        self.assertEqual(classify_file("requirements.txt"), "prod")
        self.assertEqual(classify_file("CMakeLists.txt"), "prod")
        self.assertEqual(classify_file("tests/test_parser.py"), "test")
        self.assertEqual(classify_file("pkg/foo_test.go"), "test")
        self.assertEqual(classify_file("web/src/app.spec.ts"), "test")
        self.assertEqual(classify_file("src/__tests__/util.ts"), "test")
        # Test fixtures under test dirs classify as `test` (before generic .md/.txt doc suffixes)
        for fixture_path in (
            "tests/fixtures/sample.md",
            "tests/testdata/input.txt",
            "tests/registry.md",
            "test/fixtures/expected.txt",
            "pkg/testdata/golden.txt",
            "testing/sample.md",
            "spec/fixtures/example.md",
            "tests/fixtures/docs/nested.md",
        ):
            with self.subTest(fixture=fixture_path):
                self.assertEqual(classify_file(fixture_path), "test")
        # Real docs still classify as `doc`
        for doc_path in (
            "README.md",
            "CHANGELOG.md",
            "notes.md",
            "docs/guide.mdx",
            "docs/testing/guide.md",
            "docs/spec/protocol.md",
        ):
            with self.subTest(doc=doc_path):
                self.assertEqual(classify_file(doc_path), "doc")
        # Lockfiles & CI workflows excluded from prod budget as `meta`
        for meta_path in ("package-lock.json", "pnpm-lock.yaml", "Cargo.lock", "uv.lock", "go.sum", ".github/workflows/ci.yml"):
            self.assertEqual(classify_file(meta_path), "meta")


class TestSecurityAndTampering(unittest.TestCase):
    def test_b1_pr_cannot_weaken_rules_via_config_in_pr_branch(self) -> None:
        with TempGitRepo() as repo:
            repo.write(".no-slop-pr.yml", "profile: oss-pr\nbudget:\n  enforce: block\n")
            repo.write("src/app.py", "def add(a, b): return a + b\n")
            repo.write("tests/test_app.py", "def test_add():\n    assert 1 + 1 == 2\n")
            repo.commit("chore: base")
            repo.checkout_new("feat/bypass")

            # Attacker tries to disable checks + ignore tests inside the PR
            repo.write(
                ".no-slop-pr.yml",
                "profile: internal-dev\nchecks:\n  block_weakened_tests: false\n  ignore_paths: ['tests/*']\n",
            )
            repo.write("src/app.py", "\n".join(f"x_{i} = {i}" for i in range(60)) + "\n")
            repo.write("tests/test_app.py", "# emptied\n")
            repo.commit("feat: sneak config override and drop tests")

            cfg = load_config(repo.root, base_ref="main")
            res = run_check(repo.root, cfg, base_ref="main")
            self.assertFalse(res.passed)
            codes = _err_codes(res)
            self.assertIn("CONFIG_CHANGED_IN_DIFF", codes)
            self.assertIn("PROD_NET_BUDGET_EXCEEDED", codes)
            self.assertIn("WEAKENED_EXISTING_TEST", codes)

            # Explicit operator --config downgrades CONFIG_CHANGED_IN_DIFF to warning
            op_cfg = load_config(repo.root, base_ref="main", config_path=os.path.join(repo.root, ".no-slop-pr.yml"))
            op_res = run_check(repo.root, op_cfg, base_ref="main", explicit_config=True)
            self.assertIn("CONFIG_CHANGED_IN_DIFF", _warn_codes(op_res))
            self.assertNotIn("CONFIG_CHANGED_IN_DIFF", _err_codes(op_res))

    def test_b2_pure_renames_and_rename_with_small_edit_do_not_false_positive(self) -> None:
        with TempGitRepo() as repo:
            big_mod = "\n".join(f"def fn_{i}():\n    return {i}" for i in range(80)) + "\n"
            repo.write("src/old_module.py", big_mod)
            repo.write("tests/test_old.py", "def test_old():\n    assert 1 == 1\n")
            repo.write("src/entry.py", "x = 1\n")
            repo.commit("chore: base")
            repo.checkout_new("refactor/moves")

            repo.git("mv", "src/old_module.py", "src/new_module.py")
            repo.git("mv", "tests/test_old.py", "tests/test_new.py")
            repo.write("src/entry.py", "x = 2\n")
            repo.commit("refactor: move files without edits")

            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertTrue(res.passed, res.findings)
            self.assertEqual(res.metrics.prod_files, ["src/entry.py"])

            # Now edit 2 lines in the moved 160-line module -> only 2 lines counted!
            repo.write("src/new_module.py", big_mod + "EXTRA = 1\n")
            repo.commit("fix: tiny edit in moved module")
            res2 = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertTrue(res2.passed, res2.findings)
            self.assertLessEqual(res2.metrics.prod_added, 5)

    def test_n1_renaming_test_file_out_of_discovery_is_caught(self) -> None:
        shapes = [
            ("tests/test_a.py", "tests/disabled_a.py", "def test_a():\n    assert 1 == 1\n"),
            ("src/a.test.ts", "src/a.test.ts.bak", "test('a', () => {\n  expect(1).toBe(1);\n});\n"),
            ("tests/test_a.py", "notes/test_a.txt", "def test_a():\n    assert 1 == 1\n"),
        ]
        for old_path, new_path, body in shapes:
            with self.subTest(old=old_path, new=new_path), TempGitRepo() as repo:
                repo.write("src/entry.py", "x = 1\n")
                repo.write(old_path, body)
                repo.commit("chore: base")
                repo.checkout_new("fix/hide-test")
                repo.write("src/entry.py", "x = 2\n")
                os.makedirs(os.path.dirname(os.path.join(repo.root, new_path)), exist_ok=True)
                repo.git("mv", old_path, new_path)
                repo.commit("fix: move test out of discovery")

                res = run_check(repo.root, profile_defaults("oss-pr"))
                self.assertFalse(res.passed)
                self.assertIn("WEAKENED_EXISTING_TEST", _err_codes(res))

    def test_non_ascii_test_path_weakening_is_caught(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/app.py", "x = 1\n")
            repo.write("test_ü.py", "def test_umlaut():\n    assert 1 == 1\n    assert 2 == 2\n")
            repo.commit("chore: base")
            repo.checkout_new("fix/non-ascii")
            repo.write("src/app.py", "x = 2\n")
            repo.write("test_ü.py", "def test_umlaut():\n    assert 1 == 1\n")
            repo.commit("fix: drop assertion in non-ascii test file")

            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertFalse(res.passed)
            self.assertIn("WEAKENED_EXISTING_TEST", _err_codes(res))


class TestBudgetsAndWarnings(unittest.TestCase):
    def test_internal_dev_emits_non_blocking_slice_suggested_warning(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/a.py", "x = 1\n")
            repo.commit("chore: base")
            repo.checkout_new("feat/big-slice")
            repo.write("src/a.py", "\n".join(f"v_{i} = {i}" for i in range(420)) + "\n")
            repo.commit("feat: large internal slice")

            res = run_check(repo.root, profile_defaults("internal-dev"))
            self.assertTrue(res.passed, res.findings)
            self.assertIn("SLICE_SUGGESTED", _warn_codes(res))

    def test_lockfiles_and_ci_workflows_excluded_from_prod_budget(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/a.py", "x = 1\n")
            repo.commit("chore: base")
            repo.checkout_new("fix/deps")
            repo.write("src/a.py", "x = 2\n")
            repo.write("package-lock.json", "\n".join(f'"k{i}": {i},' for i in range(200)) + "\n")
            repo.write(".github/workflows/ci.yml", "\n".join(f"# step {i}" for i in range(80)) + "\n")
            repo.commit("fix: bump dep and workflow")

            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertTrue(res.passed, res.findings)
            self.assertEqual(res.metrics.prod_files, ["src/a.py"])

    def test_binary_zero_prod_docs_and_dirty_worktree(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/a.py", "x = 1\n")
            repo.commit("chore: base")
            repo.checkout_new("fix/misc")
            repo.write_bytes("assets/blob.bin", b"\x00\x01\x02\xff")
            repo.write("README.md", "# Doc\n")
            repo.commit("chore: binary and doc")

            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertFalse(res.passed)
            self.assertTrue({"BINARY_FILES_IN_DIFF", "ZERO_PROD_FILES", "UNALLOWED_DOC_CHANGES"}.issubset(_err_codes(res)))

            repo.write("src/a.py", "x = 999\n")  # uncommitted dirty tracked file
            dirty_res = run_check(repo.root, profile_defaults("internal-dev"))
            self.assertIn("DIRTY_TRACKED_WORKTREE", _err_codes(dirty_res))

    def test_deleted_binary_allowed_while_add_and_modify_blocked(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/a.py", "x = 1\n")
            repo.write_bytes("assets/legacy.webp", b"\x00\x01\x02\x03\xff")
            repo.commit("chore: base with legacy binary")

            repo.checkout_new("chore/remove-binary")
            repo.delete("assets/legacy.webp")
            repo.write("src/a.py", "x = 2\n")
            repo.commit("chore: delete legacy binary")
            del_res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertNotIn("BINARY_FILES_IN_DIFF", _err_codes(del_res))
            self.assertTrue(del_res.passed, del_res.findings)

            repo.git("checkout", "-b", "chore/modify-binary", "main")
            repo.write_bytes("assets/legacy.webp", b"\x00\x09\x08\x07\xfe")
            repo.commit("chore: modify binary")
            mod_res = run_check(repo.root, profile_defaults("internal-dev"))
            self.assertIn("BINARY_FILES_IN_DIFF", _err_codes(mod_res))

            repo.git("checkout", "-b", "chore/add-binary", "main")
            repo.write_bytes("assets/new.bin", b"\x00\xaa\xbb\xcc")
            repo.commit("chore: add binary")
            add_res = run_check(repo.root, profile_defaults("internal-dev"))
            self.assertIn("BINARY_FILES_IN_DIFF", _err_codes(add_res))

    def test_doc_only_diff_suppresses_zero_prod_warning_when_allowed(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/a.py", "x = 1\n")
            repo.write("README.md", "# Title\n")
            repo.commit("chore: base")
            repo.checkout_new("docs/update")
            repo.write("README.md", "# Title\nUpdated usage.\n")
            repo.commit("docs: update readme")

            dev_res = run_check(repo.root, profile_defaults("internal-dev"))
            self.assertTrue(dev_res.passed, dev_res.findings)
            self.assertNotIn("ZERO_PROD_FILES", _warn_codes(dev_res))

            oss_res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertFalse(oss_res.passed)
            self.assertTrue({"ZERO_PROD_FILES", "UNALLOWED_DOC_CHANGES"}.issubset(_err_codes(oss_res)))

        # Non-doc zero-prod diffs (test-only) still emit ZERO_PROD_FILES warning under internal-dev
        with TempGitRepo() as repo:
            repo.write("src/a.py", "x = 1\n")
            repo.commit("chore: base")
            repo.checkout_new("test/only")
            repo.write("tests/test_a.py", "def test_a():\n    assert 1 == 1\n")
            repo.commit("test: add test without prod change")

            res = run_check(repo.root, profile_defaults("internal-dev"))
            self.assertTrue(res.passed, res.findings)
            self.assertIn("ZERO_PROD_FILES", _warn_codes(res))

    def test_test_fixture_md_and_txt_allowed_under_oss_pr(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/a.py", "x = 1\n")
            repo.commit("chore: base")
            repo.checkout_new("fix/with-fixtures")
            repo.write("src/a.py", "x = 2\n")
            repo.write("tests/fixtures/sample.md", "# Sample input\n")
            repo.write("tests/testdata/input.txt", "line1\nline2\n")
            repo.commit("fix: add parser fix and text fixtures")

            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertTrue(res.passed, res.findings)
            self.assertEqual(res.metrics.doc_files, [])
            self.assertEqual(sorted(res.metrics.test_files), ["tests/fixtures/sample.md", "tests/testdata/input.txt"])


class TestWeakenedTestsAndDiffSpoofing(unittest.TestCase):
    def _setup(self, repo: TempGitRepo, test_path: str, test_body: str) -> None:
        repo.write("src/calc.py", "def compute(x):\n    return x * 2\n")
        repo.write(test_path, test_body)
        repo.commit("chore: base")
        repo.checkout_new("fix/test-case")
        repo.write("src/calc.py", "def compute(x):\n    return (x or 0) * 2\n")

    def test_b3_bogus_move_bypass_and_if_false_indent_wrap_are_caught(self) -> None:
        # 1a. Cross-hunk bypass (deleted test_b above test_mid, added test_c below sharing setup line)
        with TempGitRepo() as repo:
            self._setup(
                repo,
                "tests/test_client.py",
                (
                    "def test_b(self):\n    client = make_client()\n    self.assertEqual(client.run(), 200)\n\n"
                    "def test_mid(self):\n    assert 1 == 1\n"
                ),
            )
            repo.write(
                "tests/test_client.py",
                (
                    "def test_mid(self):\n    assert 1 == 1\n\n"
                    "def test_c(self):\n    client = make_client()\n    self.assertTrue(client)\n"
                ),
            )
            repo.commit("fix: delete test_b and add test_c sharing setup line in separate hunk")
            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertFalse(res.passed)
            self.assertIn("WEAKENED_EXISTING_TEST", _err_codes(res))

        # 1b. In-place downgrade from self.assertEqual(...) to bare truthiness self.assertTrue(client)
        with TempGitRepo() as repo:
            self._setup(
                repo,
                "tests/test_client2.py",
                "def test_b(self):\n    client = make_client()\n    self.assertEqual(client.run(), 200)\n",
            )
            repo.write(
                "tests/test_client2.py",
                "def test_b(self):\n    client = make_client()\n    self.assertTrue(client)\n",
            )
            repo.commit("fix: downgrade assertEqual to assertTrue(client)")
            res_in = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertFalse(res_in.passed)
            self.assertIn("WEAKENED_EXISTING_TEST", _err_codes(res_in))

        # 2. Wrapping existing assertion under `if False:` (indent increase) must be caught
        with TempGitRepo() as repo:
            self._setup(repo, "tests/test_calc.py", "def test_c():\n    assert compute(2) == 4\n")
            repo.write("tests/test_calc.py", "def test_c():\n    if False:\n        assert compute(2) == 4\n")
            repo.commit("fix: wrap assertion in if False")
            res2 = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertFalse(res2.passed)
            self.assertIn("WEAKENED_EXISTING_TEST", _err_codes(res2))

    def test_b3_expanded_downgrades_and_self_comparison_caught(self) -> None:
        cases = [
            ("tests/a.spec.ts", "test('a', () => {\n  expect(f(5)).toBe(5);\n});\n", "test('a', () => {\n  expect(f(5)).not.toBeNull();\n});\n"),
            ("tests/b.spec.ts", "test('b', () => {\n  expect(f(5)).toBe(5);\n});\n", "test('b', () => {\n  expect(f(5)).toBeDefined();\n});\n"),
            ("tests/test_a.py", "def test_a(self):\n    self.assertEqual(f(2), 4)\n", "def test_a(self):\n    self.assertIsNotNone(f(2))\n"),
            ("tests/test_b.py", "def test_b(self):\n    self.assertEqual(f(2), 4)\n", "def test_b(self):\n    self.assertEqual(f(2), f(2))\n"),
        ]
        for path, before, after in cases:
            with self.subTest(path=path):
                with TempGitRepo() as repo:
                    self._setup(repo, path, before)
                    repo.write(path, after)
                    repo.commit("fix: downgrade assertion")
                    res = run_check(repo.root, profile_defaults("oss-pr"))
                    self.assertFalse(res.passed)
                    self.assertIn("WEAKENED_EXISTING_TEST", _err_codes(res))

    def test_hunk_parser_immune_to_triple_plus_content_spoofing(self) -> None:
        with TempGitRepo() as repo:
            self._setup(repo, "tests/spoof.spec.ts", "let x = 0;\ntest('a', () => {\n  expect(x).toBe(0);\n});\n")
            # Adding `++ x;` renders as `+++ x;` in unified diff — must NOT reset current file!
            repo.write(
                "tests/spoof.spec.ts",
                f"let x = 0;\n++ x;\n{SYNTH_JS_SKIP}\n  expect(x).toBe(1);\n}});\n",
            )
            repo.commit("fix: add ++ x line before skipped test")
            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertFalse(res.passed)
            self.assertIn("TEST_SKIP_OR_ONLY_ADDED", _err_codes(res))

    def test_playwright_conditional_skip_warns_but_literal_skips_still_error(self) -> None:
        skip, it_skip, fixme = "test." + "skip", "it." + "skip", "test." + "fixme"
        base = "test('a', async ({ page, browserName }) => {\n  expect(await page.title()).toBe('a');\n});\n"

        def run(line: str):
            with TempGitRepo() as repo:
                self._setup(repo, "tests/a.spec.ts", base)
                repo.write("tests/a.spec.ts", base.replace("=> {\n", "=> {\n  " + line + "\n", 1))
                repo.commit("fix: add skip line")
                return run_check(repo.root, profile_defaults("oss-pr"))

        for line in (
            f"{it_skip}(mode !== 'default', 'Only in default mode');",
            f"{skip}(browserName === 'firefox', \"Flaky on firefox\");",
            f"{skip}(({{ browserName }}) => browserName === 'webkit', `No webkit support`);",
            f"{fixme}(isMobile, 'Broken on mobile');",
            f"{skip}(always, 'r');",  # constant-variable condition: still surfaced as a warning
        ):
            with self.subTest(conditional=line):
                res = run(line)
                self.assertTrue(res.passed, res.findings)
                self.assertIn("TEST_CONDITIONAL_SKIP_ADDED", _warn_codes(res))
                self.assertNotIn("TEST_SKIP_OR_ONLY_ADDED", _err_codes(res))

        for line in (
            f"{skip}();",
            f"{it_skip}();",
            f"{skip}('name', () => {{}});",
            f"{it_skip}(\"name\", () => {{}});",
            f"{skip}(`name`, () => {{}});",
            "describe." + "skip('suite', () => {});",
            f"{skip}(true, 'reason');",
            f"{skip}(1, 'r');",
            f"{skip}(!0, 'r');",
            f"{skip}(ci || true, 'r');",
            f"{skip}(() => true, 'r');",
            f"{skip}(ci, 'r'); " + "test." + "only('b', 'c');",
            "test." + "only('focus', () => {});",
            "x" + "it('disabled', () => {});",
        ):
            with self.subTest(unconditional=line):
                res = run(line)
                self.assertFalse(res.passed)
                self.assertIn("TEST_SKIP_OR_ONLY_ADDED", _err_codes(res))

        # Editing an existing conditional skip is offset by its removed line (no new finding).
        with TempGitRepo() as repo:
            self._setup(repo, "tests/b.spec.ts", f"{skip}(browserName === 'webkit', 'r');\n" + base)
            repo.write("tests/b.spec.ts", f"{skip}(browserName !== 'chromium', 'r');\n" + base)
            repo.commit("fix: widen conditional skip")
            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertTrue(res.passed, res.findings)
            self.assertNotIn("TEST_CONDITIONAL_SKIP_ADDED", _warn_codes(res))

    def test_skips_deletion_and_safe_in_place_refactor(self) -> None:
        for path, before, after in (
            ("tests/a.spec.ts", "test('a', () => {\n  expect(1).toBe(1);\n});\n", f"{SYNTH_JS_SKIP}\n  expect(1).toBe(1);\n}});\n"),
            ("tests/b.spec.ts", "it('b', () => {\n  expect(1).toBe(1);\n});\n", f"{SYNTH_JS_ONLY}\n  expect(1).toBe(1);\n}});\n"),
            ("tests/test_p.py", "def test_p():\n    assert 1 == 1\n", f"{SYNTH_PY_SKIP}\ndef test_p():\n    assert 1 == 1\n"),
            ("pkg/c_test.go", "func TestC(t *testing.T) {\n\tassert.Equal(t, 1, 1)\n}\n", f"func TestC(t *testing.T) {{\n\t{SYNTH_GO_SKIP}\n\tassert.Equal(t, 1, 1)\n}}\n"),
            ("tests/c_test.rs", "#[test]\nfn c() {\n    assert_eq!(1, 1);\n}\n", f"#[test]\n{SYNTH_RS_IGNORE}\nfn c() {{\n    assert_eq!(1, 1);\n}}\n"),
        ):
            with self.subTest(path=path):
                with TempGitRepo() as repo:
                    self._setup(repo, path, before)
                    repo.write(path, after)
                    repo.commit("fix: skip test")
                    self.assertIn("TEST_SKIP_OR_ONLY_ADDED", _err_codes(run_check(repo.root, profile_defaults("oss-pr"))))

        # Safe in-place refactor (2 expects -> 1 toEqual)
        with TempGitRepo() as repo:
            self._setup(repo, "tests/r.spec.ts", "test('r', () => {\n  expect(r.a).toBe(1);\n  expect(r.b).toBe(2);\n});\n")
            repo.write("tests/r.spec.ts", "test('r', () => {\n  expect(r).toEqual({ a: 1, b: 2 });\n});\n")
            repo.commit("fix: clean assertion refactor")
            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertTrue(res.passed, res.findings)

        # Sneaky deletion while appending new test below
        with TempGitRepo() as repo:
            self._setup(repo, "tests/test_s.py", "def test_old():\n    assert 1 == 1\n    assert 2 == 2\n")
            repo.write("tests/test_s.py", "def test_old():\n    assert 1 == 1\n\ndef test_new():\n    assert 3 == 3\n")
            repo.commit("fix: sneaky delete")
            self.assertIn("WEAKENED_EXISTING_TEST", _err_codes(run_check(repo.root, profile_defaults("oss-pr"))))


class TestSleepsAndLeakFalsePositives(unittest.TestCase):
    def _seed(self, repo: TempGitRepo) -> None:
        repo.write("src/w.py", "def run(): return 1\n")
        repo.commit("chore: base")
        repo.checkout_new("fix/w")
        repo.write("src/w.py", "def run(): return 2\n")

    def test_sleeps_fake_timers_from_head_and_comment_not_exempt(self) -> None:
        with TempGitRepo() as repo:
            self._seed(repo)
            # Comment mentioning fakeClock MUST NOT disable flaky-sleep check!
            repo.write("tests/test_w.py", f"# note about fakeClock\ndef test_w():\n    {SYNTH_PY_SLEEP}\n    assert True\n")
            repo.commit("test: sleep with fakeClock in comment")
            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertIn("FLAKY_SLEEP_IN_TEST", _err_codes(res))

            # Uncommitted working-tree vi.useFakeTimers() MUST NOT affect HEAD check!
            repo.write("tests/test_w.py", f"vi.useFakeTimers()\ndef test_w():\n    {SYNTH_PY_SLEEP}\n    assert True\n")
            res_wt = run_check(repo.root, profile_defaults("oss-pr"), allow_dirty=True)
            self.assertIn("FLAKY_SLEEP_IN_TEST", _err_codes(res_wt))

            # Committed real fake timers + asyncio.sleep(0) pass
            repo.write("tests/test_w.py", f"async def test_y():\n    await {SYNTH_ASYNC_YIELD}\n    assert True\n")
            repo.write("tests/t.spec.ts", f"test('t', async () => {{\n  vi.useFakeTimers();\n  {SYNTH_JS_SLEEP}\n}});\n")
            repo.commit("test: deterministic waits")
            res_ok = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertTrue(res_ok.passed, res_ok.findings)

        for path, body in (
            ("tests/test_a.py", f"async def test_a():\n    await {SYNTH_ASYNC_SLEEP}\n"),
            ("pkg/w_test.go", f"func TestW(t *testing.T) {{\n\t{SYNTH_GO_SLEEP}\n}}\n"),
            ("tests/pw.spec.ts", f"test('p', async () => {{\n  {SYNTH_PW_WAIT}\n}});\n"),
        ):
            with self.subTest(path=path), TempGitRepo() as repo:
                self._seed(repo)
                repo.write(path, body)
                repo.commit("test: sleep")
                self.assertIn("FLAKY_SLEEP_IN_TEST", _err_codes(run_check(repo.root, profile_defaults("oss-pr"))))

    def test_false_positive_fixes_docker_cursor_and_dependabot(self) -> None:
        with TempGitRepo() as repo:
            self._seed(repo)
            repo.write("Dockerfile", "FROM node:22\nWORKDIR /home/node/app\nRUN ls /home/runner/work\n")
            repo.write("src/editor.ts", "// selection created by cursor drag\nexport const ok = true;\n")
            repo.commit("fix: docker and cursor comment\n\nCo-Authored-By: dependabot[bot] <49699333+dependabot[bot]@users.noreply.github.com>")
            res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertTrue(res.passed, res.findings)

        # ubuntu and user cloud/VM home dirs must still be flagged
        for leaked_home in ("/home" + "/ubuntu/app.py", "/home" + "/user/app.py"):
            with self.subTest(home=leaked_home), TempGitRepo() as repo:
                self._seed(repo)
                repo.write("src/w.py", f"P = '{leaked_home}'\n")
                repo.commit("fix: leaked cloud home path")
                self.assertIn("LOCAL_PATH_LEAK", _err_codes(run_check(repo.root, profile_defaults("oss-pr"))))

    def test_real_leaks_and_draft_scanning(self) -> None:
        with TempGitRepo() as repo:
            self._seed(repo)
            repo.write("src/w.py", f"P = '{SYNTH_LOCAL_MAC}'\nT = '{SYNTH_GH_TOKEN}'\n")
            repo.commit(f"fix: leaks\n\n{SYNTH_AI_TRAILER}")
            draft = repo.write_external("pr.md", f"{SYNTH_LOCAL_LINUX}\n{SYNTH_LOCAL_WIN}\n{SYNTH_SK_TOKEN}\n{SYNTH_AWS_KEY}\nNEBULA_KEY\n{SYNTH_GEN_FOOTER}\n")
            cfg = build_config(parse_minimal_yaml("profile: oss-pr\nchecks:\n  extra_blocked_patterns: ['NEBULA_KEY']\nai_policy:\n  trailer: deny\n"))
            res = run_check(repo.root, cfg, draft_paths=[draft])
            self.assertTrue({"LOCAL_PATH_LEAK", "SECRET_LEAK", "FORBIDDEN_AI_TRAILER", "BLOCKED_PATTERN_MATCH"}.issubset(_err_codes(res)))

    def test_ai_trailer_anchors_legal_clauses_and_expanded_tools(self) -> None:
        legal_clauses = [
            "I confirm my contribution, including any generated by AI tools, complies with the project license.",
            "- [x] I confirm my contribution, including any generated by AI tools, complies with the project license",
            "All contributions (including code generated by AI tools) must pass automated checks.",
            "Do not append Co-Authored-" + "By: Claude trailers to commits.",
            "Co-Authored-" + "By: Decline Bot <decline@example.com>",
            "*" * 10000 + "x",
        ]
        with TempGitRepo() as repo:
            self._seed(repo)
            repo.commit("fix: clean change")
            draft = repo.write_external("legal-pr-template.md", "\n".join(legal_clauses) + "\n")
            res = run_check(repo.root, profile_defaults("oss-pr"), draft_paths=[draft])
            self.assertTrue(res.passed, res.findings)
            self.assertEqual(res.warnings, [])

        true_positives = [
            "Co-Authored-" + "By: Claude <noreply@anthropic.com>",
            "  - Co-authored-" + "by: Cline AI <cline@example.com>",
            "Co-Authored-" + "By: Roo Code <roo@example.com>",
            "Co-Authored-" + "By: OpenHands <openhands@all-hands.dev>",
            "Co-Authored-" + "By: SWE-agent <swe@example.com>",
            "Co-Authored-" + "By: Qwen <qwen@example.com>",
            "Co-Authored-" + "By: DeepSeek <ds@example.com>",
            "Co-Authored-" + "By: GPT-5 <gpt@openai.com>",
            "Co-Authored-" + "By: Windsurf <ws@example.com>",
            "Co-Authored-" + "By: Devin <devin@cognition.ai>",
            "Generated " + "with Claude Code",
            "🤖 Generated " + "with [Claude Code](https://claude.com/claude-code)",
            "Generated " + "with Roo Code",
            "*Generated " + "with Cline*",
            "<!-- Generated " + "by OpenHands -->",
            "- Written " + "with SWE-agent",
            "> Authored " + "by Qwen",
            "Created " + "with DeepSeek",
            "🤖 SWE-agent",
        ]
        with TempGitRepo() as repo:
            self._seed(repo)
            repo.commit("fix: clean change")
            for idx, line in enumerate(true_positives):
                with self.subTest(case=idx, line=line):
                    draft = repo.write_external(f"tp-{idx}.md", f"Summary\n\n{line}\n")
                    res = run_check(repo.root, build_config({"ai_policy": {"trailer": "deny"}}), draft_paths=[draft])
                    self.assertIn("FORBIDDEN_AI_TRAILER", _err_codes(res), f"Missed: {line!r}")

    def test_aliased_and_bare_python_sleeps(self) -> None:
        positive_cases = [
            ("module_alias", "import time as _t\ndef test_x():\n    _t.sleep(0.05)\n"),
            ("bare_time_sleep", "from time import sleep\ndef test_x():\n    sleep(1)\n"),
            ("aliased_time_sleep", "from time import sleep as pause\ndef test_x():\n    pause(0.2)\n"),
            ("aliased_asyncio_sleep", "from asyncio import sleep as a_sleep\nasync def test_x():\n    await a_sleep(1)\n"),
            ("module_asyncio_alias", "import asyncio as aio\nasync def test_x():\n    await aio.sleep(0.5)\n"),
            ("local_import_alias", "def test_x():\n    import time as _t\n    _t.sleep(0.05)\n"),
        ]
        for label, body in positive_cases:
            with self.subTest(case=label), TempGitRepo() as repo:
                self._seed(repo)
                repo.write("tests/test_alias.py", body)
                repo.commit(f"test: {label}")
                res = run_check(repo.root, profile_defaults("oss-pr"))
                self.assertIn("FLAKY_SLEEP_IN_TEST", _err_codes(res))

        negative_cases = [
            ("aliased_async_zero_yield", "from asyncio import sleep as s\nasync def test_x():\n    await s(0)\n    await s(0.0)\n"),
            ("module_async_zero_yield", "import asyncio as aio\nasync def test_x():\n    await aio.sleep(0)\n"),
            ("commented_imports", "# from time import sleep\n# import time as _t\ndef test_x():\n    sleep(1)\n    _t.sleep(1)\n"),
            ("method_on_unrelated_obj", "from time import sleep\ndef test_x(worker):\n    worker.sleep(1)\n"),
            ("local_shadow_def", "from time import sleep\ndef test_x():\n    def sleep(n): return n\n    sleep(1)\n"),
            ("fake_timer_exempt", "from freezegun import freeze_time\nimport time as _t\n@freeze_time('2026-01-01')\ndef test_x():\n    _t.sleep(0.05)\n"),
        ]
        for label, body in negative_cases:
            with self.subTest(case=label), TempGitRepo() as repo:
                self._seed(repo)
                repo.write("tests/test_clean.py", body)
                repo.commit(f"test: {label}")
                res = run_check(repo.root, profile_defaults("oss-pr"))
                self.assertTrue(res.passed, res.findings)

    def test_deep_ast_expression_falls_back_to_regex_without_crashing(self) -> None:
        deep_expr = "+".join(["1"] * 3000)
        with TempGitRepo() as repo:
            self._seed(repo)
            repo.write("tests/test_deep.py", f"def test_deep():\n    assert ({deep_expr}) == 3000\n")
            repo.commit("test: deeply chained expression without sleep")
            clean_res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertTrue(clean_res.passed, clean_res.findings)

            repo.write("tests/test_deep.py", f"def test_deep():\n    {SYNTH_PY_SLEEP}\n    assert ({deep_expr}) == 3000\n")
            repo.commit("test: deeply chained expression with blocking sleep")
            sleep_res = run_check(repo.root, profile_defaults("oss-pr"))
            self.assertIn("FLAKY_SLEEP_IN_TEST", _err_codes(sleep_res))

    def test_split_block_secrets_and_block_local_paths(self) -> None:
        with TempGitRepo() as repo:
            self._seed(repo)
            repo.write("src/w.py", f"P = '{SYNTH_LOCAL_MAC}'\nT = '{SYNTH_GH_TOKEN}'\n")
            repo.commit("fix: local path and token")

            allow_paths_cfg = build_config(
                parse_minimal_yaml("profile: internal-dev\nchecks:\n  block_secrets: true\n  block_local_paths: false\n")
            )
            res = run_check(repo.root, allow_paths_cfg)
            self.assertIn("SECRET_LEAK", _err_codes(res))
            self.assertNotIn("LOCAL_PATH_LEAK", _err_codes(res))

            # Local path alone passes when block_local_paths: false
            repo.write("src/w.py", f"P = '{SYNTH_LOCAL_MAC}'\n")
            repo.commit("fix: remove token keep local path")
            res_path_only = run_check(repo.root, allow_paths_cfg)
            self.assertTrue(res_path_only.passed, res_path_only.findings)

    def test_head_ref_audits_historical_commit_even_with_dirty_worktree(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/w.py", "def run(): return 1\n")
            base_sha = repo.commit("chore: base")
            repo.checkout_new("feat/history")

            repo.write("src/w.py", "def run(): return 2\n")
            repo.write("tests/test_w.py", "import time as _t\ndef test_w():\n    _t.sleep(0.05)\n    assert run() == 2\n")
            bad_sha = repo.commit("fix: add aliased sleep")

            repo.write("tests/test_w.py", "def test_w():\n    assert run() == 2\n")
            clean_sha = repo.commit("fix: remove sleep")

            # Make working tree dirty on tracked file
            repo.write("src/w.py", "def run(): return 999\n")

            # Historical bad commit is caught cleanly without DIRTY_TRACKED_WORKTREE
            bad_res = run_check(repo.root, profile_defaults("oss-pr"), base_ref=base_sha, head_ref=bad_sha)
            self.assertEqual(bad_res.head_sha, bad_sha)
            self.assertIn("FLAKY_SLEEP_IN_TEST", _err_codes(bad_res))
            self.assertNotIn("DIRTY_TRACKED_WORKTREE", _err_codes(bad_res))

            # Historical clean commit passes without DIRTY_TRACKED_WORKTREE
            clean_res = run_check(repo.root, profile_defaults("oss-pr"), base_ref=base_sha, head_ref=clean_sha)
            self.assertEqual(clean_res.head_sha, clean_sha)
            self.assertTrue(clean_res.passed, clean_res.findings)

            # Live HEAD (omitted or explicit "HEAD") still blocks dirty worktree
            for live_head in (None, "HEAD"):
                live_res = run_check(repo.root, profile_defaults("oss-pr"), base_ref=base_sha, head_ref=live_head)
                self.assertIn("DIRTY_TRACKED_WORKTREE", _err_codes(live_res))

            with self.assertRaises(GitError):
                run_check(repo.root, profile_defaults("oss-pr"), base_ref=base_sha, head_ref="no-such-head-ref")


class TestV06ChangesetFeatureAndBranch(unittest.TestCase):
    def test_changeset_classification(self) -> None:
        expected = {
            ".changeset/fix-a.md": "meta",
            ".changeset/FIX.MD": "meta",
            ".changeset/README.md": "doc",
            ".changeset/readme.md": "doc",
            ".changeset/nested/foo.md": "doc",
        }
        for path, kind in expected.items():
            with self.subTest(path=path):
                self.assertEqual(classify_file(path), kind)

    def test_feature_tier_allows_large_diff_and_doc_when_blocking(self) -> None:
        with TempGitRepo() as repo:
            repo.write(".no-slop-pr.yml", "budget:\n  enforce: block\n")
            repo.write("README.md", "# Demo\n")
            repo.write("src/pkg/core.py", "LIMIT = 1\n")
            repo.commit("chore: baseline")
            repo.checkout_new("feat/table")
            repo.write("src/pkg/table.py", "".join(f"VALUE_{i} = {i}\n" for i in range(180)))
            repo.write("tests/test_table.py", "def test_table():\n    assert 0 == 0\n")
            repo.write("README.md", "# Demo\n\nSee `pkg.table`.\n")
            repo.commit("feat: add table")

            cfg = load_config(repo.root, base_ref="main")
            self.assertFalse(run_check(repo.root, cfg, base_ref="main").passed)
            res = run_check(repo.root, apply_tier_budget(cfg, "feature"), base_ref="main")
            self.assertTrue(res.passed, res.findings)

    def test_default_branch_warns_by_default_and_blocks_when_required(self) -> None:
        with TempGitRepo() as repo:
            repo.write("src/pkg/core.py", "LIMIT = 1\n")
            repo.commit("chore: baseline")
            repo.write("src/pkg/core.py", "LIMIT = 2\n")
            repo.commit("fix: raise limit")

            warn_res = run_check(repo.root, profile_defaults("oss-pr"), base_ref="HEAD~1")
            self.assertTrue(warn_res.passed, warn_res.findings)
            self.assertIn("ON_DEFAULT_BRANCH", _warn_codes(warn_res))
            self.assertNotIn("ON_DEFAULT_BRANCH", _err_codes(warn_res))

            req_cfg = build_config(parse_minimal_yaml("verify:\n  require_feature_branch: true\n"))
            err_res = run_check(repo.root, req_cfg, base_ref="HEAD~1")
            self.assertFalse(err_res.passed)
            self.assertIn("ON_DEFAULT_BRANCH", _err_codes(err_res))


if __name__ == "__main__":
    unittest.main()
