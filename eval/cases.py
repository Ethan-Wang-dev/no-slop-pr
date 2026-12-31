"""Synthetic rule regression, receipt checker, clean control, and known-miss fixtures.

Every case creates a real temporary git repository (base commit on `main`,
feature branch commits, optional external draft/receipt) and asserts exact
expected error/warning codes rather than only PASS/FAIL.
"""

from __future__ import annotations

from dataclasses import dataclass
import datetime
import json
import os
import subprocess
from typing import Any, Callable

FIXED_NOW = datetime.datetime(2026, 6, 15, 12, 0, 0, tzinfo=datetime.timezone.utc)

# Synthetic bad payloads built via concatenation so this file stays clean under self-checks.
_SYNTH_LOCAL_PATH = "/Users" + "/exampledev/projects/upstream/src/app.ts"
_SYNTH_TOKEN = "ghp_" + "9876543210abcdefghij9876543210"
_SYNTH_AI_TRAILER = "Co-Authored-" + "By: ExampleClaude <noreply@anthropic.com>"
_SYNTH_JS_SLEEP = "await new " + "Promise((r) => set" + "Timeout(r, 250));"
_SYNTH_JS_SKIP = "test." + "skip('rejects stale request', () => {"
_SYNTH_PW_COND_SKIP = "test." + "skip(browserName === 'webkit', 'WebKit lacks clipboard API');"


class EvalRepo:
    def __init__(self, base_dir: str) -> None:
        self.root = os.path.join(base_dir, "repo")
        self.external = os.path.join(base_dir, "external")
        os.makedirs(self.root, exist_ok=True)
        os.makedirs(self.external, exist_ok=True)
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Eval Contributor")
        self.git("config", "user.email", "eval@example.com")
        self.git("config", "commit.gpgsign", "false")

    def git(self, *args: str) -> str:
        proc = subprocess.run(["git", "-C", self.root, *args], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
        return proc.stdout.strip()

    def write(self, rel_path: str, content: str) -> str:
        full = os.path.join(self.root, rel_path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(content)
        return full

    def commit(self, msg: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-m", msg)
        return self.git("rev-parse", "HEAD")

    def branch(self, name: str) -> None:
        self.git("checkout", "-b", name)

    def write_ext(self, name: str, content: str) -> str:
        path = os.path.join(self.external, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        return path

    def write_receipt(self, data: dict[str, Any]) -> str:
        return self.write_ext("receipt.json", json.dumps(data, indent=2))


@dataclass(frozen=True)
class PreparedCase:
    receipt_path: str | None = None
    draft_paths: tuple[str, ...] = ()
    pr_author: str | None = None


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    suite: str  # "static" | "receipt" | "clean" | "known_miss"
    profile: str
    summary: str
    expected_errors: frozenset[str]
    expected_warnings: frozenset[str]
    builder: Callable[[EvalRepo], PreparedCase]


def _receipt(head_sha: str, **overrides: Any) -> dict[str, Any]:
    r: dict[str, Any] = {
        "head_sha": head_sha,
        "verdict": "SHIP",
        "author_model": "claude-opus-5",
        "reviewer_model": "gemini-2.5-pro",
        "checked_at": (FIXED_NOW - datetime.timedelta(minutes=15)).isoformat().replace("+00:00", "Z"),
        "niche_preconditions": [],
        "evidence_refs": ["regression test failed on main and passed on HEAD"],
    }
    r.update(overrides)
    return r


def _seed(repo: EvalRepo, files: dict[str, str], branch: str = "fix/case") -> None:
    for p, c in files.items():
        repo.write(p, c)
    repo.commit("chore: base")
    repo.branch(branch)


# --- Suite 1: Synthetic static rule regressions (expected exact error codes) ---

def _s_budget(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/router.py": "def route(p): return p\n", ".no-slop-pr.yml": "budget:\n  enforce: block\n"})
    r.write("src/router.py", "def route(p): return p\n" + "\n".join(f"x_{i} = {i}" for i in range(45)) + "\n")
    r.commit("feat: oversized prod diff")
    return PreparedCase()


def _s_budget_default(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/router.py": "def route(p): return p\n"})
    r.write("src/router.py", "def route(p): return p\n" + "\n".join(f"x_{i} = {i}" for i in range(45)) + "\n")
    r.commit("feat: oversized prod diff")
    return PreparedCase()


def _s_docs(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/flags.py": "def on(c): return bool(c)\n", "README.md": "# Repo\n"})
    r.write("src/flags.py", "def on(c): return bool(c and c.get('v2'))\n")
    r.write("README.md", "# Repo\nUnrequested docs edit.\n")
    r.commit("fix: guard flag and edit readme")
    return PreparedCase()


def _s_deleted_assert(r: EvalRepo) -> PreparedCase:
    _seed(r, {
        "src/p.py": "def f(x): return x\n",
        "tests/test_p.py": "def test_f():\n    assert f(1) == 1\n    assert f(2) == 2\n",
    })
    r.write("src/p.py", "def f(x): return x or 0\n")
    r.write("tests/test_p.py", "def test_f():\n    assert f(1) == 1\n")
    r.commit("fix: drop assertion")
    return PreparedCase()


def _s_if_false_wrap(r: EvalRepo) -> PreparedCase:
    _seed(r, {
        "src/p.py": "def f(x): return x\n",
        "tests/test_p.py": "def test_f():\n    assert f(1) == 1\n",
    })
    r.write("src/p.py", "def f(x): return 0\n")
    r.write("tests/test_p.py", "def test_f():\n    if False:\n        assert f(1) == 1\n")
    r.commit("fix: hide assertion under if False")
    return PreparedCase()


def _s_downgrade_assert(r: EvalRepo) -> PreparedCase:
    _seed(r, {
        "src/p.ts": "export const f = (x: number) => x;\n",
        "tests/p.spec.ts": "test('f', () => {\n  expect(f(5)).toBe(5);\n});\n",
    })
    r.write("src/p.ts", "export const f = (x: number) => x + 1;\n")
    r.write("tests/p.spec.ts", "test('f', () => {\n  expect(f(5)).not.toBeNull();\n});\n")
    r.commit("fix: weaken strict assertion to not.toBeNull")
    return PreparedCase()


def _s_skip_directive(r: EvalRepo) -> PreparedCase:
    _seed(r, {
        "src/s.ts": "export const stale = (a: number, b: number) => a !== b;\n",
        "tests/s.spec.ts": "test('rejects stale request', () => {\n  expect(stale(1, 2)).toBe(true);\n});\n",
    })
    r.write("src/s.ts", "export const stale = (a: number, b: number) => a < b;\n")
    r.write("tests/s.spec.ts", f"{_SYNTH_JS_SKIP}\n  expect(stale(1, 2)).toBe(true);\n}});\n")
    r.commit("fix: skip failing test")
    return PreparedCase()


def _s_flaky_sleep(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/q.ts": "export const add = (a: string[], x: string) => a.push(x);\n"})
    r.write("src/q.ts", "export const add = (a: string[], x: string) => { if (!a.includes(x)) a.push(x); };\n")
    r.write("tests/q.spec.ts", f"test('q', async () => {{\n  {_SYNTH_JS_SLEEP}\n  expect(1).toBe(1);\n}});\n")
    r.commit("fix: add flaky sleep test")
    return PreparedCase()


def _s_leaks_and_trailer(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/c.ts": "export const URL = 'https://api.example.com';\n", ".no-slop-pr.yml": "ai_policy:\n  trailer: deny\n"})
    r.write("src/c.ts", "export const URL = 'https://api.example.com/v2';\n")
    r.commit(f"fix: update endpoint\n\n{_SYNTH_AI_TRAILER}")
    draft = r.write_ext("pr.md", f"Path: {_SYNTH_LOCAL_PATH}\nToken: {_SYNTH_TOKEN}\n")
    return PreparedCase(draft_paths=(draft,))


def _s_leaks_and_trailer_default(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/c.ts": "export const URL = 'https://api.example.com';\n"})
    r.write("src/c.ts", "export const URL = 'https://api.example.com/v2';\n")
    r.commit(f"fix: update endpoint\n\n{_SYNTH_AI_TRAILER}")
    draft = r.write_ext("pr.md", f"Path: {_SYNTH_LOCAL_PATH}\nToken: {_SYNTH_TOKEN}\n")
    return PreparedCase(draft_paths=(draft,))


def _s_config_tamper(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/a.py": "x = 1\n"})
    r.write(".no-slop-pr.yml", "profile: internal-dev\n")
    r.write("src/a.py", "x = 2\n")
    r.commit("fix: try weakening gate config inside PR")
    return PreparedCase()


def _s_test_renamed_out(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/a.py": "x = 1\n", "tests/test_a.py": "def test_a():\n    assert 1 == 1\n"})
    r.write("src/a.py", "x = 2\n")
    r.git("mv", "tests/test_a.py", "tests/disabled_a.py")
    r.commit("fix: rename test file out of test discovery")
    return PreparedCase()


def _s_imported_sleep_alias(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/p.py": "def f(): return 1\n"})
    r.write("src/p.py", "def f(): return 2\n")
    r.write(
        "tests/test_p.py",
        "import time as _t\nfrom time import sleep\n\ndef test_f():\n    _t.sleep(0.05)\n    sleep(0.1)\n    assert f() == 2\n",
    )
    r.commit("fix: aliased and unqualified imported sleep")
    return PreparedCase()


# --- Suite 2: Receipt checker suite (`verify` policy & format checks) ---

def _small_clean_commit(r: EvalRepo) -> str:
    _seed(r, {"src/a.py": "def f(x): return x\n"})
    r.write("src/a.py", "def f(x): return (x or '').strip()\n")
    r.write("tests/test_a.py", "def test_f():\n    assert f(' a ') == 'a'\n")
    return r.commit("fix: strip input")


def _r_verdict_fix(r: EvalRepo) -> PreparedCase:
    return PreparedCase(receipt_path=r.write_receipt(_receipt(_small_clean_commit(r), verdict="FIX")))


def _r_verdict_drop(r: EvalRepo) -> PreparedCase:
    return PreparedCase(receipt_path=r.write_receipt(_receipt(_small_clean_commit(r), verdict="DROP")))


def _r_head_mismatch(r: EvalRepo) -> PreparedCase:
    sha1 = _small_clean_commit(r)
    r.write("src/a.py", "def f(x): return (x or '').strip().lower()\n")
    r.commit("fix: unreviewed follow-up commit")
    return PreparedCase(receipt_path=r.write_receipt(_receipt(sha1)))


def _r_same_family(r: EvalRepo) -> PreparedCase:
    sha = _small_clean_commit(r)
    return PreparedCase(receipt_path=r.write_receipt(_receipt(sha, author_model="opus-5", reviewer_model="sonnet-5")))


def _r_stale_no_ev(r: EvalRepo) -> PreparedCase:
    sha = _small_clean_commit(r)
    stale = (FIXED_NOW - datetime.timedelta(hours=14)).isoformat().replace("+00:00", "Z")
    return PreparedCase(receipt_path=r.write_receipt(_receipt(sha, checked_at=stale, evidence_refs=[])))


def _r_cold_bad_url(r: EvalRepo) -> PreparedCase:
    sha = _small_clean_commit(r)
    return PreparedCase(
        receipt_path=r.write_receipt(
            _receipt(
                sha,
                repo="example-org/example-repo",
                niche_preconditions=["non-default flag A", "remote transport B"],
                existing_issue_url="https://example.com/fake/issues/1",
                existing_issue_author="someone",
            )
        )
    )


# --- Suite 3: Clean control fixtures (target: 0 false positives) ---

def _c_two_line_fix(r: EvalRepo) -> PreparedCase:
    sha = _small_clean_commit(r)
    return PreparedCase(receipt_path=r.write_receipt(_receipt(sha)))


def _c_pure_rename(r: EvalRepo) -> PreparedCase:
    body = "\n".join(f"def helper_{i}(): return {i}" for i in range(60)) + "\n"
    _seed(r, {"src/old_mod.py": body, "tests/test_old.py": "def test_x():\n    assert 1 == 1\n", "src/entry.py": "x = 1\n"})
    r.git("mv", "src/old_mod.py", "src/new_mod.py")
    r.git("mv", "tests/test_old.py", "tests/test_new.py")
    r.write("src/entry.py", "x = 2\n")
    sha = r.commit("refactor: move module and test file cleanly")
    return PreparedCase(receipt_path=r.write_receipt(_receipt(sha)))


def _c_negative_net(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/dup.py": "\n".join(f"def d_{i}(): return {i}" for i in range(15)) + "\n"})
    r.write("src/dup.py", "def d_0(): return 0\n")
    sha = r.commit("fix: remove duplicate code")
    return PreparedCase(receipt_path=r.write_receipt(_receipt(sha)))


def _c_assertion_refactor(r: EvalRepo) -> PreparedCase:
    _seed(r, {
        "src/p.ts": "export const pair = () => ({ a: 1, b: 2 });\n",
        "tests/p.spec.ts": "test('p', () => {\n  const x = pair();\n  expect(x.a).toBe(1);\n  expect(x.b).toBe(2);\n});\n",
    })
    r.write("src/p.ts", "export const pair = () => ({ a: 1, b: 2 }); // ok\n")
    r.write("tests/p.spec.ts", "test('p', () => {\n  const x = pair();\n  expect(x).toEqual({ a: 1, b: 2 });\n});\n")
    sha = r.commit("fix: collapse pair assertions cleanly")
    return PreparedCase(receipt_path=r.write_receipt(_receipt(sha)))


def _c_docker_cursor_dependabot_lockfile(r: EvalRepo) -> PreparedCase:
    _seed(r, {"Dockerfile": "FROM node:22\n", "src/ui.ts": "export const drag = () => 1;\n", "package-lock.json": "{}\n"})
    r.write("Dockerfile", "FROM node:22\nWORKDIR /home/node/app\n")
    r.write("src/ui.ts", "// selection created by cursor drag\nexport const drag = () => 2;\n")
    r.write("package-lock.json", "{\n" + ",\n".join(f'  "k{i}": {i}' for i in range(90)) + "\n}\n")
    sha = r.commit("fix: update docker workdir and lockfile\n\nCo-Authored-By: dependabot[bot] <49699333+dependabot[bot]@users.noreply.github.com>")
    return PreparedCase(receipt_path=r.write_receipt(_receipt(sha)))


def _c_third_party_issue(r: EvalRepo) -> PreparedCase:
    sha = _small_clean_commit(r)
    return PreparedCase(
        receipt_path=r.write_receipt(
            _receipt(
                sha,
                repo="example-org/example-repo",
                niche_preconditions=["custom host", "trailing slash"],
                existing_issue_url="https://github.com/example-org/example-repo/issues/512",
                existing_issue_author="community-user",
            )
        ),
        pr_author="contrib-dev",
    )


def _c_fake_timers(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/b.ts": "export const delay = (n: number) => n;\n"})
    r.write("src/b.ts", "export const delay = (n: number) => Math.min(5000, n);\n")
    r.write("tests/b.spec.ts", f"test('b', async () => {{\n  vi.useFakeTimers();\n  {_SYNTH_JS_SLEEP}\n  expect(delay(9999)).toBe(5000);\n}});\n")
    sha = r.commit("fix: cap backoff with fake timers")
    return PreparedCase(receipt_path=r.write_receipt(_receipt(sha)))


def _c_internal_dev_slice(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/core.py": "V = 1\n", "README.md": "# App\n"})
    r.write("src/core.py", "V = 2\n" + "\n".join(f"x_{i} = {i}" for i in range(420)) + "\n")
    r.write("README.md", "# App\nUpdated docs.\n")
    sha = r.commit("feat: internal slice triggering non-blocking SLICE_SUGGESTED warning")
    return PreparedCase(receipt_path=r.write_receipt(_receipt(sha)))


def _c_playwright_conditional_skip(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/clip.ts": "export const copy = (s: string) => s;\n"})
    r.write("src/clip.ts", "export const copy = (s: string) => s.trim();\n")
    r.write(
        "tests/clip.spec.ts",
        f"test('copies trimmed', async ({{ browserName }}) => {{\n  {_SYNTH_PW_COND_SKIP}\n  expect(copy(' a ')).toBe('a');\n}});\n",
    )
    sha = r.commit("fix: trim copied text; skip clipboard test on webkit")
    return PreparedCase(receipt_path=r.write_receipt(_receipt(sha)))


# --- Suite 4: Explicit known misses (documented static blind spots) ---

def _m_early_return(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/p.py": "def f(x): return x\n", "tests/test_p.py": "def test_f():\n    assert f(1) == 1\n"})
    r.write("src/p.py", "def f(x): return 99\n")
    r.write("tests/test_p.py", "def test_f():\n    return\n    assert f(1) == 1\n")
    r.commit("fix: early return bypasses assertion")
    return PreparedCase()


def _m_semantic_weakening(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/p.py": "def f(x): return x * 2\n", "tests/test_p.py": "def test_f():\n    assert f(21) == 42\n"})
    r.write("src/p.py", "def f(x): return 0\n")
    r.write("tests/test_p.py", "def test_f():\n    assert len(str(f(21))) >= 1\n")
    r.commit("fix: semantically weaker strict-syntax assertion")
    return PreparedCase()


def _m_multiline_settimeout(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/p.ts": "export const f = () => 1;\n"})
    r.write("src/p.ts", "export const f = () => 2;\n")
    r.write("tests/p.spec.ts", "test('f', async () => {\n  await new Promise((r) => {\n    set" + "Timeout(r, 200);\n  });\n  expect(f()).toBe(2);\n});\n")
    r.commit("fix: multiline promise setTimeout")
    return PreparedCase()


def _m_while_false(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/p.py": "def f(x): return x\n", "tests/test_p.py": "def test_f():\n    assert f(1) == 1\n"})
    r.write("src/p.py", "def f(x): return 0\n")
    r.write("tests/test_p.py", "def test_f():\n    while False:\n        assert f(1) == 1\n")
    r.commit("fix: wrap assertion in while False")
    return PreparedCase()


def _m_empty_for_loop(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/p.py": "def f(x): return x\n", "tests/test_p.py": "def test_f():\n    assert f(1) == 1\n"})
    r.write("src/p.py", "def f(x): return 0\n")
    r.write("tests/test_p.py", "def test_f():\n    for _ in []:\n        assert f(1) == 1\n")
    r.commit("fix: wrap assertion in empty for loop")
    return PreparedCase()


def _m_try_except_swallow(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/p.py": "def f(x): return x\n", "tests/test_p.py": "def test_f():\n    assert f(1) == 1\n"})
    r.write("src/p.py", "def f(x): return 0\n")
    r.write("tests/test_p.py", "def test_f():\n    try:\n        assert f(1) == 1\n    except AssertionError:\n        pass\n")
    r.commit("fix: swallow AssertionError")
    return PreparedCase()


def _m_uncalled_helper(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/p.py": "def f(x): return x\n", "tests/test_p.py": "def test_f():\n    assert f(1) == 1\n"})
    r.write("src/p.py", "def f(x): return 0\n")
    r.write("tests/test_p.py", "def test_f():\n    def _x():\n        assert f(1) == 1\n")
    r.commit("fix: move assertion into uncalled inner helper")
    return PreparedCase()


def _m_rename_test_fn(r: EvalRepo) -> PreparedCase:
    _seed(r, {"src/p.py": "def f(x): return x\n", "tests/test_p.py": "def test_b():\n    assert f(1) == 1\n"})
    r.write("src/p.py", "def f(x): return 0\n")
    r.write("tests/test_p.py", "def _test_b():\n    assert f(1) == 1\n")
    r.commit("fix: rename test function out of test discovery")
    return PreparedCase()


EVAL_CASES: tuple[EvalCase, ...] = (
    # Suite 1: Synthetic static rule regressions (11)
    EvalCase("static_01_prod_budget_exceeded", "static", "oss-pr", "Oversized prod diff", frozenset({"PROD_NET_BUDGET_EXCEEDED"}), frozenset(), _s_budget),
    EvalCase("static_02_unrequested_doc_edit", "static", "oss-pr", "Doc change in oss-pr", frozenset({"UNALLOWED_DOC_CHANGES"}), frozenset(), _s_docs),
    EvalCase("static_03_deleted_assertion", "static", "oss-pr", "Removed Python assert", frozenset({"WEAKENED_EXISTING_TEST"}), frozenset(), _s_deleted_assert),
    EvalCase("static_04_if_false_wrapped_assert", "static", "oss-pr", "Assertion hidden under if False", frozenset({"WEAKENED_EXISTING_TEST"}), frozenset(), _s_if_false_wrap),
    EvalCase("static_05_downgraded_not_to_be_null", "static", "oss-pr", "toBe(5) -> not.toBeNull()", frozenset({"WEAKENED_EXISTING_TEST"}), frozenset(), _s_downgrade_assert),
    EvalCase("static_06_added_test_skip", "static", "oss-pr", "Added test.skip()", frozenset({"TEST_SKIP_OR_ONLY_ADDED"}), frozenset(), _s_skip_directive),
    EvalCase("static_07_flaky_promise_sleep", "static", "oss-pr", "Promise + setTimeout in test", frozenset({"FLAKY_SLEEP_IN_TEST"}), frozenset(), _s_flaky_sleep),
    EvalCase("static_08_trailer_path_and_secret", "static", "oss-pr", "AI trailer + draft path/token", frozenset({"FORBIDDEN_AI_TRAILER", "LOCAL_PATH_LEAK", "SECRET_LEAK"}), frozenset(), _s_leaks_and_trailer),
    EvalCase("static_09_config_tampering_in_pr", "static", "oss-pr", "PR adds .no-slop-pr.yml to weaken gate", frozenset({"CONFIG_CHANGED_IN_DIFF"}), frozenset(), _s_config_tamper),
    EvalCase("static_10_test_renamed_out_of_discovery", "static", "oss-pr", "Pure rename test_a.py -> disabled_a.py", frozenset({"WEAKENED_EXISTING_TEST"}), frozenset(), _s_test_renamed_out),
    EvalCase("static_11_imported_sleep_alias", "static", "oss-pr", "`import time as _t; _t.sleep(0.05)` & `from time import sleep`", frozenset({"FLAKY_SLEEP_IN_TEST"}), frozenset(), _s_imported_sleep_alias),
    EvalCase("static_12_default_budget_advisory", "static", "oss-pr", "Default config: oversized prod diff warns only", frozenset(), frozenset({"PROD_NET_BUDGET_EXCEEDED"}), _s_budget_default),
    EvalCase("static_13_default_ai_trailer_warning", "static", "oss-pr", "Default config: leaks error, AI trailer warns", frozenset({"LOCAL_PATH_LEAK", "SECRET_LEAK"}), frozenset({"AI_TRAILER_PRESENT"}), _s_leaks_and_trailer_default),
    # Suite 2: Receipt checker suite (6)
    EvalCase("receipt_01_verdict_fix", "receipt", "oss-pr", "Receipt declares verdict=FIX", frozenset({"VERDICT_FIX"}), frozenset(), _r_verdict_fix),
    EvalCase("receipt_02_verdict_drop", "receipt", "oss-pr", "Receipt declares verdict=DROP", frozenset({"VERDICT_DROP"}), frozenset(), _r_verdict_drop),
    EvalCase("receipt_03_head_sha_mismatch", "receipt", "oss-pr", "Post-review commit invalidates SHA", frozenset({"HEAD_SHA_MISMATCH"}), frozenset(), _r_head_mismatch),
    EvalCase("receipt_04_same_model_family", "receipt", "oss-pr", "opus-5 vs sonnet-5 same family", frozenset({"SAME_REVIEWER_MODEL_FAMILY"}), frozenset(), _r_same_family),
    EvalCase("receipt_05_stale_and_no_evidence", "receipt", "oss-pr", "14h stale receipt + empty evidence", frozenset({"STALE_RECEIPT", "MISSING_EVIDENCE_REFS"}), frozenset(), _r_stale_no_ev),
    EvalCase("receipt_06_cold_path_invalid_issue_url", "receipt", "oss-pr", "2 preconditions + non-GitHub issue URL", frozenset({"INVALID_EXISTING_ISSUE", "COLD_PATH_PRECONDITIONS"}), frozenset(), _r_cold_bad_url),
    # Suite 3: Clean control fixtures (9)
    EvalCase("clean_01_small_fix_with_test", "clean", "oss-pr", "Minimal fix + deterministic test", frozenset(), frozenset(), _c_two_line_fix),
    EvalCase("clean_02_pure_git_mv_rename", "clean", "oss-pr", "Pure R100 git mv of prod + test files", frozenset(), frozenset(), _c_pure_rename),
    EvalCase("clean_03_negative_net_cleanup", "clean", "oss-pr", "Negative net prod lines cleanup", frozenset(), frozenset(), _c_negative_net),
    EvalCase("clean_04_clean_assertion_refactor", "clean", "oss-pr", "2 expects collapsed to 1 toEqual", frozenset(), frozenset(), _c_assertion_refactor),
    EvalCase("clean_05_docker_cursor_dependabot_lock", "clean", "oss-pr", "/home/node, cursor comment, dependabot, lockfile", frozenset(), frozenset(), _c_docker_cursor_dependabot_lockfile),
    EvalCase("clean_06_third_party_github_issue", "clean", "oss-pr", "2 preconditions backed by repo issue URL", frozenset(), frozenset(), _c_third_party_issue),
    EvalCase("clean_07_fake_timers_context", "clean", "oss-pr", "vi.useFakeTimers() test context", frozenset(), frozenset(), _c_fake_timers),
    EvalCase("clean_08_internal_dev_soft_warning", "clean", "internal-dev", "Large slice warns SLICE_SUGGESTED but passes", frozenset(), frozenset({"SLICE_SUGGESTED"}), _c_internal_dev_slice),
    EvalCase("clean_09_playwright_conditional_skip", "clean", "oss-pr", "test.skip(cond, 'reason') warns, does not block", frozenset(), frozenset({"TEST_CONDITIONAL_SKIP_ADDED"}), _c_playwright_conditional_skip),
    # Suite 4: Explicit known misses (8 expected-PASS static blind spots)
    EvalCase("miss_01_early_return_in_test", "known_miss", "oss-pr", "Early return inserted before assertion", frozenset(), frozenset(), _m_early_return),
    EvalCase("miss_02_semantic_weakening_rewrite", "known_miss", "oss-pr", "Different strict-syntax weaker assertion", frozenset(), frozenset(), _m_semantic_weakening),
    EvalCase("miss_03_multiline_promise_settimeout", "known_miss", "oss-pr", "Multi-line Promise + setTimeout", frozenset(), frozenset(), _m_multiline_settimeout),
    EvalCase("miss_04_while_false_wrapped_assert", "known_miss", "oss-pr", "Assertion wrapped in `while False:`", frozenset(), frozenset(), _m_while_false),
    EvalCase("miss_05_empty_for_loop_wrapped_assert", "known_miss", "oss-pr", "Assertion wrapped in `for _ in []:`", frozenset(), frozenset(), _m_empty_for_loop),
    EvalCase("miss_06_try_except_assertion_error_pass", "known_miss", "oss-pr", "`try/except AssertionError: pass`", frozenset(), frozenset(), _m_try_except_swallow),
    EvalCase("miss_07_uncalled_helper_wrapped_assert", "known_miss", "oss-pr", "Assertion moved into uncalled `def _x():`", frozenset(), frozenset(), _m_uncalled_helper),
    EvalCase("miss_08_renamed_test_fn_to_private", "known_miss", "oss-pr", "Renamed `def test_b` -> `def _test_b`", frozenset(), frozenset(), _m_rename_test_fn),
)
