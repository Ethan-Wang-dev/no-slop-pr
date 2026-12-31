"""Tests for the reverse reproduction engine and the helpers it relies on."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from no_slop_pr.agent_runner import run_local_command
from no_slop_pr.config import ConfigError, ReproVerifyConfig
from no_slop_pr.git_ops import GitError, create_detached_worktree, get_merge_base
from no_slop_pr.pipeline import repro_verify
from no_slop_pr.pipeline.repro_verify import (
    CONTROL_MARKER,
    JUnitParseError,
    ReproTerminated,
    ReproVerifyResult,
    detect_rust_mixed_prod_test,
    glob_to_regex,
    parse_junit_xml,
    redact_local_paths,
    run_repro_verify,
)
from tests.helpers import TempGitRepo

BUGGY = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
LOAD_CALC = "import os\nimport sys\n\nsys.path.insert(0, os.getcwd())\n\nimport calc\n\n"
SENSITIVE_TEST = LOAD_CALC + "assert calc.add(2, 3) == 5\n"
INSENSITIVE_TEST = LOAD_CALC + "assert callable(calc.add)\n"

RUNNER = """\
import os
import pathlib
import signal
import sys
import time

mode, junit, owner = sys.argv[1], sys.argv[2], int(sys.argv[3])
source = pathlib.Path("calc.py").read_bytes()
corrupted = source.startswith(b")]}<<<<<<<")
fixed = b"a + b" in source
if mode == "timeout":
    time.sleep(60)
if mode == "sigterm":
    os.kill(owner, signal.SIGTERM)
    time.sleep(60)
if mode == "sigint" and corrupted:
    os.kill(owner, signal.SIGINT)
    time.sleep(60)
passed = fixed if mode in ("verified", "collection") else not corrupted
if junit != "-":
    case = '<testcase classname="calc" name="adds">%s</testcase>'
    detail = "" if passed else '<failure message="wrong"/>'
    if mode == "collection" and not passed:
        case = '<testcase classname="" name="calc">%s</testcase>'
        detail = '<error message="collection failure">ImportError</error>'
    report = "<testsuites><testsuite>" + case % detail + "</testsuite></testsuites>"
    pathlib.Path(junit).write_text(report)
sys.exit(0 if passed else 1)
"""

STUBBORN = """\
import os
import signal
import subprocess
import sys
import time

signal.signal(signal.SIGTERM, signal.SIG_IGN)
log, depth = sys.argv[1], int(sys.argv[2])
with open(log, "a") as handle:
    handle.write(f"{os.getpid()}\\n")
if depth:
    subprocess.Popen([sys.executable, __file__, log, str(depth - 1)])
time.sleep(60)
"""

BACKGROUND = """\
import subprocess
import sys

child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
with open(sys.argv[1], "w") as handle:
    handle.write(f"{child.pid}\\n")
"""

RUST_BASE = """\
pub fn add(a: i32, b: i32) -> i32 {
    a - b
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn adds() {
        assert_eq!(add(2, 2), 0);
    }
}
"""

RUST_TRICKY = r"""const DOC: &str = "#[cfg(test)] mod fake {";
const RAW: &str = r#"#[cfg(test)] { "quoted" "#;
/* outer /* #[cfg(test)] mod x { */ still a comment */
fn pick<'a>(value: &'a str) -> char { if value == "}" { '{' } else { '\'' } }
#[cfg(all(test, unix))]
mod tests {
    const BRACE: char = '}';
}
#[cfg(not(test))]
fn prod_only() {}
fn after() {}
"""


def _cmd(*args: object) -> str:
    return " ".join(shlex.quote(str(arg)) for arg in (sys.executable, *args))


OK_CMD = _cmd("-c", "pass")


def _git(cwd: Path, *args: str) -> str:
    identity = {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    done = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**os.environ, **identity},
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return done.stdout.strip()


def _open_repo(case: unittest.TestCase) -> TempGitRepo:
    manager = TempGitRepo()
    repo = manager.__enter__()
    case.addCleanup(manager.__exit__, None, None, None)
    return repo


def _make_tmp(case: unittest.TestCase) -> Path:
    path = Path(os.path.realpath(tempfile.mkdtemp(prefix="repro-tests-")))
    case.addCleanup(shutil.rmtree, path, ignore_errors=True)
    return path


def _pid_gone(pid: int, timeout_s: float = 3.0) -> bool:
    """Wait for a PID to disappear; an unreaped zombie counts as gone."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            state = ""
        if state == "Z":
            return True
        threading.Event().wait(0.02)
    return False


class TestGlobToRegex(unittest.TestCase):
    def assert_glob(self, pattern: str, matches: list[str], rejects: list[str]) -> None:
        regex = glob_to_regex(pattern)
        for path in matches:
            self.assertIsNotNone(regex.match(path), f"{pattern} should match {path}")
        for path in rejects:
            self.assertIsNone(regex.match(path), f"{pattern} should not match {path}")

    def test_double_star_prefix_matches_zero_or_more_segments(self) -> None:
        self.assert_glob(
            "**/*.test.ts",
            ["a.test.ts", "src/x/a.test.ts"],
            ["a.test.tsx", "a_test.ts", "src/a.test.ts/b"],
        )
        self.assert_glob("src/**/a.py", ["src/a.py", "src/x/y/a.py"], ["src/xa.py"])

    def test_double_star_suffix_matches_any_depth(self) -> None:
        self.assert_glob("tests/**", ["tests/t.py", "tests/a/b/t.py"], ["src/tests/t.py", "tests"])

    def test_single_wildcards_stay_within_a_segment(self) -> None:
        self.assert_glob("src/*.py", ["src/a.py"], ["src/a/b.py"])
        self.assert_glob("a?c", ["abc"], ["a/c", "ac"])

    def test_character_classes(self) -> None:
        self.assert_glob("t[0-9].py", ["t1.py"], ["tx.py"])
        self.assert_glob("t[!0-9].py", ["tx.py"], ["t1.py", "t/.py"])
        self.assert_glob("a[b", ["a[b"], ["ab"])

    def test_metacharacters_and_normalization(self) -> None:
        self.assert_glob("a+(b).py", ["a+(b).py"], ["aab.py", "a+(b)xpy"])
        self.assert_glob(".\\tests\\*.py", ["tests/a.py"], ["./tests/a.py"])

    def test_invalid_range_is_a_config_error(self) -> None:
        with self.assertRaises(ConfigError):
            glob_to_regex("[z-a]")


class TestRedaction(unittest.TestCase):
    def test_home_paths_are_redacted(self) -> None:
        mac = "/" + "Users" + "/alice/project/a.py"
        linux = "/" + "home" + "/alice/project/a.py"
        windows = "C:\\" + "Users" + "\\alice\\project\\a.py"
        with mock.patch.dict(os.environ, {"HOME": "/srv/people/bob"}):
            for path in (mac, linux, windows):
                with self.subTest(path=path):
                    redacted = redact_local_paths(f"at {path}:12")
                    self.assertNotIn("alice", redacted)
                    self.assertTrue(redacted.endswith(":12"))

    def test_shared_ci_homes_are_kept(self) -> None:
        path = "/" + "home" + "/runner/work/a.py"
        with mock.patch.dict(os.environ, {"HOME": "/srv/people/bob"}):
            self.assertEqual(redact_local_paths(path), path)

    def test_current_home_is_redacted(self) -> None:
        with mock.patch.dict(os.environ, {"HOME": "/srv/people/bob"}):
            self.assertNotIn("bob", redact_local_paths("open /srv/people/bob/x.txt"))
            self.assertIn("bobby", redact_local_paths("open /srv/people/bobby/x.txt"))


class TestGitOpsReproHelpers(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = _open_repo(self)
        self.root = Path(self.repo.root)
        self.tmp = _make_tmp(self)
        self.repo.write("a.txt", "one\n")
        self.repo.git("add", "-A")
        self.repo.commit("first")
        self.first = self.repo.head_sha()

    def test_merge_base_of_diverged_commits(self) -> None:
        tree = _git(self.root, "rev-parse", "HEAD^{tree}")
        left = _git(self.root, "commit-tree", tree, "-p", self.first, "-m", "left")
        right = _git(self.root, "commit-tree", tree, "-p", self.first, "-m", "right")
        self.assertEqual(get_merge_base(self.root, left, right), self.first)

    def test_unrelated_history_has_a_shallow_clone_hint(self) -> None:
        tree = _git(self.root, "rev-parse", "HEAD^{tree}")
        orphan = _git(self.root, "commit-tree", tree, "-m", "orphan")
        with self.assertRaisesRegex(GitError, "--unshallow"):
            get_merge_base(self.root, self.first, orphan)

    def test_merge_base_rejects_unsafe_refs(self) -> None:
        for ref in ("", "--all"):
            with self.subTest(ref=ref), self.assertRaises(GitError):
                get_merge_base(self.root, ref, self.first)

    def test_worktree_is_detached_at_the_commit(self) -> None:
        path = create_detached_worktree(self.root, self.tmp / "nested" / "wt", self.first)
        self.assertEqual(_git(path, "rev-parse", "HEAD"), self.first)
        self.assertEqual(_git(path, "rev-parse", "--abbrev-ref", "HEAD"), "HEAD")

    def test_worktree_refuses_existing_paths(self) -> None:
        file_path = self.tmp / "file"
        file_path.write_text("keep")
        empty_dir = self.tmp / "empty"
        empty_dir.mkdir()
        dangling = self.tmp / "dangling"
        dangling.symlink_to(self.tmp / "nowhere")
        for path in (file_path, empty_dir, dangling):
            with self.subTest(path=path.name), self.assertRaisesRegex(GitError, "overwrite"):
                create_detached_worktree(self.root, path, self.first)
        self.assertEqual(file_path.read_text(), "keep")

    def test_worktree_refuses_paths_inside_the_repo(self) -> None:
        with self.assertRaises(GitError):
            create_detached_worktree(self.root, self.root / "wt", self.first)
        self.assertFalse((self.root / "wt").exists())

    def test_worktree_ignores_hooks(self) -> None:
        sentinel = self.tmp / "hook-ran"
        hook = self.root / ".git" / "hooks" / "post-checkout"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(sentinel))}\n")
        hook.chmod(0o755)
        create_detached_worktree(self.root, self.tmp / "wt", self.first)
        self.assertFalse(sentinel.exists())


class TestAgentRunnerReapGroup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = _make_tmp(self)
        self.log = self.tmp / "pids"

    def script(self, name: str, source: str) -> Path:
        path = self.tmp / name
        path.write_text(source)
        return path

    def logged_pids(self) -> list[int]:
        return [int(line) for line in self.log.read_text().split()]

    def test_val_043_timeout_kills_descendants_that_ignore_sigterm(self) -> None:
        command = _cmd(self.script("stubborn.py", STUBBORN), self.log, 2)
        result = run_local_command(command, str(self.tmp), 2, reap_group=True)
        self.assertTrue(result.timed_out)
        pids = self.logged_pids()
        self.assertEqual(len(pids), 3)
        for pid in pids:
            self.assertTrue(_pid_gone(pid), f"{pid} survived")

    def test_val_044_normal_exit_reaps_background_processes(self) -> None:
        command = _cmd(self.script("background.py", BACKGROUND), self.log)
        result = run_local_command(command, str(self.tmp), 30, reap_group=True)
        self.assertEqual((result.exit_code, result.timed_out), (0, False))
        self.assertTrue(_pid_gone(self.logged_pids()[0]))

    def test_base_exception_kills_the_group(self) -> None:
        class Abort(BaseException):
            pass

        def abort(signum: int, frame: object) -> None:
            raise Abort

        previous = signal.signal(signal.SIGALRM, abort)
        self.addCleanup(signal.signal, signal.SIGALRM, previous)
        self.addCleanup(signal.setitimer, signal.ITIMER_REAL, 0)
        command = _cmd(self.script("stubborn.py", STUBBORN), self.log, 1)
        signal.setitimer(signal.ITIMER_REAL, 1.5)
        with self.assertRaises(Abort):
            run_local_command(command, str(self.tmp), 30)
        pids = self.logged_pids()
        self.assertTrue(pids)
        for pid in pids:
            self.assertTrue(_pid_gone(pid), f"{pid} survived")

    def test_git_hook_variables_are_stripped_and_overrides_applied(self) -> None:
        names = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
        command = _cmd("-c", "import json, os; print(json.dumps(dict(os.environ)))")
        with mock.patch.dict(os.environ, {name: "/nonexistent" for name in names}):
            result = run_local_command(
                command,
                str(self.tmp),
                30,
                strip_sensitive_env=True,
                env_overrides={"TMPDIR": str(self.tmp)},
            )
        child_env = json.loads(result.stdout)
        self.assertFalse(set(names) & set(child_env))
        self.assertEqual(child_env["TMPDIR"], str(self.tmp))


class TestParseJUnit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = _make_tmp(self)
        self.tree = self.tmp / "tree"
        self.tree.mkdir()
        self.path = self.tree / "report.xml"

    def assert_rejected(self, reason: str, path: Path | None = None, **kwargs: Any) -> None:
        with self.assertRaises(JUnitParseError) as caught:
            parse_junit_xml(path or self.path, self.tree, **kwargs)
        self.assertEqual(caught.exception.reason, reason)

    def test_outcomes_and_conservative_duplicates(self) -> None:
        self.path.write_text(
            "<testsuite>"
            '<testcase classname="c" name="ok"/>'
            '<testcase classname="c" name="bad"><failure/></testcase>'
            '<testcase classname="c" name="boom"><error message="x"/></testcase>'
            '<testcase classname="c" name="skip"><skipped/></testcase>'
            '<testcase classname="c" name="dup"><failure/></testcase>'
            '<testcase classname="c" name="dup"/>'
            "</testsuite>"
        )
        summary = parse_junit_xml(self.path, self.tree)
        outcomes = {name: outcome for (_, name), outcome in summary.outcomes.items()}
        self.assertEqual(
            outcomes,
            {"ok": "pass", "bad": "fail", "boom": "error", "skip": "skip", "dup": "fail"},
        )
        self.assertFalse(summary.has_collection_error)

    def test_collection_errors(self) -> None:
        reports = {
            "message": '<testsuite><testcase classname="a" name="b">'
            '<error message="Collection failure"/></testcase></testsuite>',
            "import": '<testsuite><testcase classname="" name="b">'
            "<error>ModuleNotFoundError: x</error></testcase></testsuite>",
            "empty suite": '<testsuites><testsuite errors="1"/></testsuites>',
        }
        for label, report in reports.items():
            with self.subTest(label):
                self.path.write_text(report)
                self.assertTrue(parse_junit_xml(self.path, self.tree).has_collection_error)

    def test_missing_and_malformed_reports(self) -> None:
        self.assert_rejected("junit_missing")
        for text in ("<testsuite>", "<html/>", ""):
            with self.subTest(text=text):
                self.path.write_text(text)
                self.assert_rejected("junit_invalid")

    def test_hostile_reports_are_rejected(self) -> None:
        doctype = '<!doctype x [<!entity a "b">]><testsuite/>'
        self.path.write_text(doctype)
        self.assert_rejected("junit_invalid")
        self.path.write_bytes(('<?xml version="1.0" encoding="utf-16"?>' + doctype).encode("utf-16"))
        self.assert_rejected("junit_invalid")
        self.path.write_text("<testsuite>" + " " * 100 + "</testsuite>")
        self.assert_rejected("junit_invalid", max_bytes=64)

    def test_symlinks_outside_the_worktree_are_rejected(self) -> None:
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "report.xml").write_text("<testsuite/>")
        self.path.symlink_to(outside / "report.xml")
        self.assert_rejected("junit_invalid")
        (self.tree / "linked").symlink_to(outside, target_is_directory=True)
        self.assert_rejected("junit_invalid", self.tree / "linked" / "report.xml")


class TestReproVerifyEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = _open_repo(self)
        self.root = Path(self.repo.root)
        self.external = Path(self.repo.external_dir)
        self.tmp = _make_tmp(self)
        patcher = mock.patch.object(tempfile, "tempdir", str(self.tmp))
        patcher.start()
        self.addCleanup(patcher.stop)

    def commit(self, message: str) -> str:
        self.repo.git("add", "-A")
        self.repo.commit(message)
        return self.repo.head_sha()

    def make_fix(self, test_source: str = SENSITIVE_TEST) -> tuple[str, str]:
        self.repo.write("calc.py", BUGGY)
        base = self.commit("base")
        self.repo.write("calc.py", FIXED)
        self.repo.write("tests/test_calc.py", test_source)
        return base, self.commit("fix")

    def config(self, **changes: Any) -> ReproVerifyConfig:
        settings: dict[str, Any] = {
            "test_cmd": _cmd("tests/test_calc.py"),
            "timeout_sec": 30,
            "reruns": 0,
        }
        return ReproVerifyConfig(**{**settings, **changes})

    def verify(
        self, base: str, head: str, cfg: ReproVerifyConfig, **kwargs: Any
    ) -> ReproVerifyResult:
        return run_repro_verify(self.root, base, head, cfg, **kwargs)

    def script(self, name: str, source: str) -> Path:
        path = self.external / name
        path.write_text(source)
        return path

    def runner(self, mode: str, junit: str = "") -> str:
        return _cmd(self.script("runner.py", RUNNER), mode, junit or "-", os.getpid())

    def snapshot(self) -> dict[str, Any]:
        tracked = [path for path in _git(self.root, "ls-files", "-z").split("\0") if path]
        return {
            "worktrees": _git(self.root, "worktree", "list", "--porcelain"),
            "branches": _git(self.root, "branch", "--list"),
            "status": _git(self.root, "status", "--porcelain"),
            "prunable": _git(self.root, "worktree", "prune", "--dry-run", "-v"),
            "files": {
                path: hashlib.sha256((self.root / path).read_bytes()).hexdigest()
                for path in tracked
            },
        }

    def assert_clean(self, before: dict[str, Any]) -> None:
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(os.listdir(self.tmp), [])

    def assert_verdict(self, result: ReproVerifyResult, status: str, reason: str) -> None:
        self.assertEqual((result.status, result.reason), (status, reason), result.evidence)

    def test_val_040_verified_with_build(self) -> None:
        base, head = self.make_fix()
        result = self.verify(base, head, self.config(build_cmd=OK_CMD, reruns=1))
        self.assert_verdict(result, "VERIFIED", "build_and_test_mismatch")
        self.assertEqual((result.merge_base, result.head_sha), (base, head))
        self.assertEqual(
            [(run["worktree"], run["stage"], run["run_index"]) for run in result.runs],
            [
                ("H", "build", 0),
                ("H", "test", 0),
                ("H", "test", 1),
                ("B1", "build", 0),
                ("B1", "test", 0),
                ("B1", "test", 1),
            ],
        )
        self.assertEqual([f.code for f in result.to_findings("fix")], ["REPRO_VERIFIED"])

    def test_val_041_not_sensitive_severity_depends_on_kind(self) -> None:
        base, head = self.make_fix(INSENSITIVE_TEST)
        result = self.verify(base, head, self.config())
        self.assert_verdict(result, "NOT_SENSITIVE", "control_failed")
        self.assertEqual(result.runs[-1]["worktree"], "B1-control")
        self.assertEqual([f.severity for f in result.to_findings(kind="fix")], ["error"])
        self.assertEqual([f.severity for f in result.to_findings(kind=None)], ["warning"])

    def test_control_handles_read_only_files(self) -> None:
        base, head = self.make_fix(INSENSITIVE_TEST)
        setup = _cmd("-c", "import os; os.chmod('calc.py', 0o444)")
        result = self.verify(base, head, self.config(setup_cmd=setup))
        self.assert_verdict(result, "NOT_SENSITIVE", "control_failed")

    def test_val_042_no_test_changes_needs_no_test_cmd(self) -> None:
        self.repo.write("calc.py", BUGGY)
        base = self.commit("base")
        self.repo.write("calc.py", FIXED)
        head = self.commit("fix")
        result = self.verify(base, head, self.config(test_cmd=""))
        self.assert_verdict(result, "SKIPPED", "no_test_changes")
        self.assertEqual(os.listdir(self.tmp), [])

    def test_no_prod_changes_is_skipped(self) -> None:
        self.repo.write("calc.py", BUGGY)
        base = self.commit("base")
        self.repo.write("tests/test_calc.py", INSENSITIVE_TEST)
        head = self.commit("tests only")
        result = self.verify(base, head, self.config(test_cmd=""))
        self.assert_verdict(result, "SKIPPED", "no_prod_changes")

    def test_missing_test_cmd_is_a_config_error(self) -> None:
        base, head = self.make_fix()
        with self.assertRaisesRegex(ConfigError, "test_cmd is required"):
            self.verify(base, head, self.config(test_cmd=" "))

    def test_overrides_are_applied_and_validated(self) -> None:
        base, head = self.make_fix()
        overrides = {"build_cmd": OK_CMD, "timeout_sec": None}
        result = self.verify(base, head, self.config(), overrides=overrides)
        self.assert_verdict(result, "VERIFIED", "build_and_test_mismatch")
        invalid: list[dict[str, Any]] = [
            {"test_cmd": ""},
            {"build_cmd": 3},
            {"timeout_sec": 0},
            {"timeout_sec": True},
            {"reruns": "1"},
            {"unknown": "x"},
        ]
        for override in invalid:
            with self.subTest(override=override), self.assertRaises(ConfigError):
                self.verify(base, head, self.config(), overrides=override)

    def test_junit_path_must_stay_inside_the_worktree(self) -> None:
        base, head = self.make_fix()
        for path in ("/abs.xml", "../up.xml", "a/../../up.xml", "."):
            with self.subTest(path=path), self.assertRaises(ConfigError):
                self.verify(base, head, self.config(junit_path=path))

    def test_val_045_existing_workdir_is_rejected(self) -> None:
        base, head = self.make_fix()
        occupied = self.external / "occupied"
        occupied.mkdir()
        (occupied / "sentinel").write_text("keep")
        empty = self.external / "empty"
        empty.mkdir()
        for workdir in (occupied, empty):
            with self.subTest(workdir=workdir.name):
                with mock.patch.object(repro_verify, "run_local_command") as run:
                    with self.assertRaises(ConfigError) as caught:
                        self.verify(base, head, self.config(), workdir=workdir)
                self.assertIn(str(workdir), str(caught.exception))
                run.assert_not_called()
        self.assertEqual((occupied / "sentinel").read_text(), "keep")
        self.assertEqual(os.listdir(empty), [])

    def test_val_046_user_worktrees_and_branches_survive(self) -> None:
        base, head = self.make_fix()
        self.repo.git("branch", "extra")
        user_tree = self.external / "user-tree"
        self.repo.git("worktree", "add", "--detach", str(user_tree), head)
        before = self.snapshot()
        workdir = self.external / "workdir"
        result = self.verify(base, head, self.config(build_cmd=OK_CMD), workdir=workdir)
        self.assert_verdict(result, "VERIFIED", "build_and_test_mismatch")
        self.assert_clean(before)
        self.assertFalse(workdir.exists())
        self.assertEqual((user_tree / "calc.py").read_text(), FIXED)

    def test_val_047_locations_inside_the_repo_are_rejected(self) -> None:
        base, head = self.make_fix()
        inside = self.root / "inside"
        with mock.patch.object(tempfile, "tempdir", str(inside)):
            with self.assertRaisesRegex(ConfigError, "outside repository"):
                self.verify(base, head, self.config())
        with self.assertRaisesRegex(ConfigError, "outside repository"):
            self.verify(base, head, self.config(), workdir=inside)
        self.assertFalse(inside.exists())
        self.assertEqual(os.listdir(self.tmp), [])

    def test_val_048_stage_failures_have_distinct_reasons(self) -> None:
        base, head = self.make_fix()
        fail = _cmd("-c", "raise SystemExit(3)")
        build = self.script(
            "build.py",
            "import pathlib\nimport sys\n\n"
            "sys.exit(0 if 'a + b' in pathlib.Path('calc.py').read_text() else 4)\n",
        )
        cases = {
            "head_setup_failed": {"setup_cmd": fail},
            "base_build_failed": {"build_cmd": _cmd(build)},
            "head_test_failed": {"test_cmd": fail},
        }
        for reason, changes in cases.items():
            with self.subTest(reason):
                result = self.verify(base, head, self.config(**changes))
                self.assert_verdict(result, "INCONCLUSIVE", reason)

    def test_val_049_control_timeout_leaves_checkout_untouched(self) -> None:
        base, head = self.make_fix(
            "import pathlib\nimport time\n\n"
            "if b'syntax control' in pathlib.Path('calc.py').read_bytes():\n"
            "    time.sleep(60)\n"
        )
        before = self.snapshot()
        result = self.verify(base, head, self.config(timeout_sec=2))
        self.assert_verdict(result, "INCONCLUSIVE", "timeout")
        self.assertEqual(result.runs[-1]["stage"], "control")
        self.assert_clean(before)

    def test_val_049_interrupted_control_restores_bytes_before_removal(self) -> None:
        base, head = self.make_fix(INSENSITIVE_TEST)
        before = self.snapshot()
        real_run = repro_verify.run_local_command
        real_remove = repro_verify.remove_worktree
        seen: list[bytes] = []

        def interrupting_run(command: str, cwd: str, timeout: int, **kwargs: Any) -> Any:
            if Path(cwd, "calc.py").read_bytes() == CONTROL_MARKER:
                raise KeyboardInterrupt
            return real_run(command, cwd, timeout, **kwargs)

        def recording_remove(repo: str, path: Path, *, force: bool = False) -> None:
            if Path(path).name == "B1":
                seen.append(Path(path, "calc.py").read_bytes())
            real_remove(repo, path, force=force)

        with (
            mock.patch.object(repro_verify, "run_local_command", interrupting_run),
            mock.patch.object(repro_verify, "remove_worktree", recording_remove),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.verify(base, head, self.config())
        self.assertEqual(seen, [BUGGY.encode()])
        self.assert_clean(before)

    def test_val_050_code_loaded_from_elsewhere_is_inconclusive(self) -> None:
        outside = self.external / "installed"
        outside.mkdir()
        (outside / "calc.py").write_text(FIXED)
        base, head = self.make_fix(
            f"import sys\n\nsys.path.insert(0, {str(outside)!r})\n\n"
            "import calc\n\nassert calc.add(2, 3) == 5\n"
        )
        result = self.verify(base, head, self.config())
        self.assert_verdict(result, "INCONCLUSIVE", "control_not_detected")

    def test_val_051_every_outcome_cleans_up(self) -> None:
        base, head = self.make_fix()
        before = self.snapshot()
        previous_int = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous_int)
        watched = tuple(
            getattr(signal, name)
            for name in ("SIGINT", "SIGTERM", "SIGHUP")
            if hasattr(signal, name)
        )
        handlers = tuple(signal.getsignal(s) for s in watched)
        for junit in ("", "report.xml"):
            verified = "junit_testcase_transition" if junit else "build_and_test_mismatch"
            cases: list[tuple[str, Any]] = [
                ("verified", verified),
                ("not_sensitive", "control_failed"),
                ("setup_fail", "head_setup_failed"),
                ("timeout", "timeout"),
                ("sigint", KeyboardInterrupt),
                ("sigterm", ReproTerminated),
            ]
            for mode, expected in cases:
                with self.subTest(mode=mode, junit=junit):
                    cfg = self.config(
                        setup_cmd=_cmd("-c", "raise SystemExit(3)") if mode == "setup_fail" else "",
                        build_cmd=OK_CMD,
                        test_cmd=self.runner(mode, junit),
                        junit_path=junit,
                        timeout_sec=2 if mode == "timeout" else 30,
                    )
                    if isinstance(expected, str):
                        self.assertEqual(self.verify(base, head, cfg).reason, expected)
                    else:
                        with self.assertRaises(expected):
                            self.verify(base, head, cfg)
                    self.assert_clean(before)
                    self.assertEqual(
                        tuple(signal.getsignal(s) for s in watched),
                        handlers,
                    )

    def test_val_052_read_only_directories_are_removed(self) -> None:
        base, head = self.make_fix(
            "import os\n\n"
            "if not os.path.exists('locked'):\n"
            "    os.makedirs('locked/inner')\n"
            "    open('locked/inner/file', 'w').close()\n"
            "    os.chmod('locked/inner', 0o500)\n"
            "    os.chmod('locked', 0o500)\n\n" + INSENSITIVE_TEST
        )
        before = self.snapshot()
        result = self.verify(base, head, self.config())
        self.assert_verdict(result, "NOT_SENSITIVE", "control_failed")
        self.assert_clean(before)

    def test_val_053_verdicts_are_repeatable(self) -> None:
        base, head = self.make_fix()
        for mode in ("verified", "not_sensitive"):
            cfg = self.config(build_cmd=OK_CMD, test_cmd=self.runner(mode))
            seen = set()
            for _ in range(3):
                result = self.verify(base, head, cfg)
                codes = tuple(finding.code for finding in result.to_findings("fix"))
                seen.add((result.status, result.reason, codes))
            with self.subTest(mode=mode):
                self.assertEqual(len(seen), 1)

    def test_val_058_bare_failure_is_insufficient(self) -> None:
        base, head = self.make_fix()
        result = self.verify(base, head, self.config())
        self.assert_verdict(result, "INCONCLUSIVE", "insufficient_signal")

    def test_val_059_junit_verdicts(self) -> None:
        base, head = self.make_fix()
        cases = {
            "verified": ("VERIFIED", "junit_testcase_transition"),
            "collection": ("INCONCLUSIVE", "junit_collection_error"),
        }
        for mode, (status, reason) in cases.items():
            with self.subTest(mode=mode):
                cfg = self.config(
                    test_cmd=self.runner(mode, "report.xml"), junit_path="report.xml", reruns=1
                )
                result = self.verify(base, head, cfg)
                self.assert_verdict(result, status, reason)
                self.assertEqual(result.runs[0]["junit"]["passed"], 1)

    def test_val_059_stale_reports_are_deleted_before_each_run(self) -> None:
        case = '<testsuite><testcase classname="calc" name="adds">%s</testcase></testsuite>'
        paths = ("report.xml", "tests/report.xml")
        self.repo.write("calc.py", BUGGY)
        for path in paths:
            self.repo.write(path, case % "<failure/>")
        base = self.commit("base")
        self.repo.write("calc.py", FIXED)
        self.repo.write("tests/test_calc.py", SENSITIVE_TEST)
        for path in paths:
            self.repo.write(path, case % "")
        head = self.commit("fix")
        for path in paths:
            with self.subTest(path=path):
                result = self.verify(base, head, self.config(junit_path=path))
                self.assert_verdict(result, "INCONCLUSIVE", "junit_missing")

    def test_val_060_inconsistent_reruns(self) -> None:
        base, head = self.make_fix()
        flaky = self.script(
            "flaky.py",
            "import pathlib\nimport sys\n\n"
            "counter = pathlib.Path(sys.argv[1])\n"
            "count = int(counter.read_text()) if counter.exists() else 0\n"
            "counter.write_text(str(count + 1))\n"
            "sys.exit(count % 2)\n",
        )
        cfg = self.config(test_cmd=_cmd(flaky, self.external / "counter"), reruns=1)
        result = self.verify(base, head, cfg)
        self.assert_verdict(result, "INCONCLUSIVE", "inconsistent_reruns")
        self.assertEqual({run["worktree"] for run in result.runs}, {"H"})

    def test_val_061_rust_inline_test_edit_is_mixed(self) -> None:
        self.repo.write("src/lib.rs", RUST_BASE)
        base = self.commit("base")
        self.repo.write("src/lib.rs", RUST_BASE.replace("a - b", "a + b").replace("0);", "4);"))
        head = self.commit("fix")
        result = self.verify(base, head, self.config(test_cmd=""))
        self.assert_verdict(result, "INCONCLUSIVE", "mixed_prod_test_file")
        self.assertIn("src/lib.rs", result.evidence)

    def test_val_061_untouched_rust_tests_are_not_mixed(self) -> None:
        self.repo.write("src/lib.rs", RUST_BASE)
        base = self.commit("base")
        self.repo.write("src/lib.rs", RUST_BASE.replace("a - b", "a + b"))
        head = self.commit("fix")
        found = detect_rust_mixed_prod_test(str(self.root), base, head, ["src/lib.rs"])
        self.assertIsNone(found)

    def test_rust_removed_test_module_is_mixed(self) -> None:
        self.repo.write("src/lib.rs", RUST_BASE)
        base = self.commit("base")
        self.repo.write("src/lib.rs", RUST_BASE.split("#[cfg(test)]")[0])
        head = self.commit("drop tests")
        found = detect_rust_mixed_prod_test(str(self.root), base, head, ["src/lib.rs"])
        self.assertEqual(found, "src/lib.rs")

    def test_rust_scanner_ignores_literals_comments_and_negated_cfg(self) -> None:
        self.assertEqual(repro_verify._rust_test_ranges(RUST_TRICKY), [(5, 8)])

    def test_rust_scanner_item_boundaries(self) -> None:
        cases = {
            "#[cfg(test)]\nuse a::{\n    b,\n};\nfn prod() {}\n": [(1, 4)],
            "#[cfg(test)]\nmod tests;\nfn prod() {}\n": [(1, 2)],
            "struct S {\n    #[cfg(test)]\n    calls: u32,\n    live: u32,\n}\n": [(2, 3)],
            "#[cfg(test)]\n#[allow(x)]\nfn f<A, B>() {\n}\nfn prod() {}\n": [(1, 4)],
            '#[cfg(feature = "test")]\nfn prod() {}\n': [],
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(repro_verify._rust_test_ranges(source), expected)

    def test_renamed_and_deleted_tests_do_not_leak_into_base(self) -> None:
        helper = "".join(f"VALUE_{index} = {index}\n" for index in range(20))
        self.repo.write("calc.py", BUGGY)
        self.repo.write("a_test.py", helper)
        self.repo.write("tests/test_old.py", "raise SystemExit(1)\n")
        base = self.commit("base")
        self.repo.delete("a_test.py")
        self.repo.delete("tests/test_old.py")
        self.repo.write("b.py", helper)
        self.repo.write("calc.py", FIXED)
        head = self.commit("rename and delete")

        log = self.external / "leaks"
        probe = self.script(
            "probe.py",
            "import os\nimport sys\n\n"
            "with open(sys.argv[1], 'a') as handle:\n"
            "    for name in ('a_test.py', 'tests/test_old.py'):\n"
            "        handle.write(f'{os.path.exists(name)}\\n')\n",
        )
        cfg = self.config(test_cmd=_cmd(probe, log), test_globs=("tests/**", "**/*_test.py"))
        plan = repro_verify._plan_changes(str(self.root), base, head, cfg)
        self.assertEqual(plan.remove_paths, ("a_test.py", "tests/test_old.py"))
        self.assertEqual(plan.overlay_paths, ())
        self.assertIn("b.py", plan.prod_paths)
        self.assertNotIn("a_test.py", plan.control_paths)
        result = self.verify(base, head, cfg)
        self.assert_verdict(result, "INCONCLUSIVE", "control_not_detected")
        self.assertEqual(set(log.read_text().split()), {"False"})

    def test_prod_file_renamed_to_test_keeps_its_base_control_path(self) -> None:
        body = "".join(f"VALUE_{index} = {index}\n" for index in range(20))
        self.repo.write("a.py", body)
        base = self.commit("base")
        self.repo.delete("a.py")
        self.repo.write("b_test.py", body)
        head = self.commit("rename")
        cfg = self.config(test_globs=("**/*_test.py",))
        plan = repro_verify._plan_changes(str(self.root), base, head, cfg)
        self.assertEqual(plan.overlay_paths, ("b_test.py",))
        self.assertEqual((plan.prod_paths, plan.control_paths), (("a.py",), ("a.py",)))

    def test_glob_characters_in_test_paths_are_literal(self) -> None:
        self.repo.write("calc.py", BUGGY)
        self.repo.write("tests/a.py", "old\n")
        base = self.commit("base")
        self.repo.write("calc.py", FIXED)
        self.repo.write("tests/[a].py", SENSITIVE_TEST)
        head = self.commit("fix")
        cfg = self.config(test_cmd=_cmd("tests/[a].py"), build_cmd=OK_CMD)
        self.assert_verdict(self.verify(base, head, cfg), "VERIFIED", "build_and_test_mismatch")

    def test_command_output_stays_out_of_the_result(self) -> None:
        base, head = self.make_fix(
            "import os\nimport pathlib\nimport sys\n\n"
            "text = 'SENTINEL ' + os.path.expanduser('~') + '/secret.txt'\n"
            "print(text)\n"
            "print(text, file=sys.stderr)\n"
            "sys.exit(0 if 'a + b' in pathlib.Path('calc.py').read_text() else 1)\n"
        )
        stream = io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": "/srv/people/bob"}):
            result = self.verify(base, head, self.config(), stderr_stream=stream)
            payload = json.dumps(result.to_dict())
        self.assertNotIn("SENTINEL", payload)
        self.assertNotIn("bob", payload)
        self.assertIn("SENTINEL", stream.getvalue())
        self.assertNotIn("bob", stream.getvalue())

    def test_result_serialization_redacts_strings(self) -> None:
        with mock.patch.dict(os.environ, {"HOME": "/srv/people/bob"}):
            result = ReproVerifyResult(
                "INCONCLUSIVE",
                "worktree_error",
                "failed at /srv/people/bob/x",
                "a" * 40,
                "b" * 40,
                ({"worktree": "H", "note": "/srv/people/bob/y"},),
            )
            self.assertNotIn("bob", json.dumps(result.to_dict()))
            finding = result.to_findings()[0]
        self.assertEqual(finding.code, "REPRO_INCONCLUSIVE")
        self.assertNotIn("bob", finding.message)

    def test_tampering_with_overlaid_tests_is_detected(self) -> None:
        base, head = self.make_fix()
        tamper = self.script(
            "tamper.py",
            "import pathlib\n\n"
            "if 'a - b' in pathlib.Path('calc.py').read_text():\n"
            "    with open('tests/test_calc.py', 'a') as handle:\n"
            "        handle.write('# changed\\n')\n",
        )
        result = self.verify(base, head, self.config(test_cmd=_cmd(tamper)))
        self.assert_verdict(result, "INCONCLUSIVE", "test_file_tampered")

    def test_inherited_git_env_does_not_overwrite_user_checkout(self) -> None:
        base, head = self.make_fix()
        dirty_test = self.root / "tests" / "test_calc.py"
        dirty_content = b"# UNCOMMITTED USER EDIT\nassert True\n"
        dirty_test.write_bytes(dirty_content)
        index_path = self.root / ".git" / "index"
        full_env = {
            "GIT_DIR": str(self.root / ".git"),
            "GIT_WORK_TREE": str(self.root),
            "GIT_INDEX_FILE": str(index_path),
        }
        for keys in (
            ("GIT_DIR",),
            ("GIT_INDEX_FILE",),
            ("GIT_DIR", "GIT_WORK_TREE"),
            ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"),
        ):
            with self.subTest(keys=keys):
                before_index = index_path.read_bytes()
                before_status = _git(self.root, "status", "--porcelain")
                with mock.patch.dict(os.environ, {k: full_env[k] for k in keys}):
                    result = self.verify(base, head, self.config(build_cmd=OK_CMD))
                self.assert_verdict(result, "VERIFIED", "build_and_test_mismatch")
                self.assertEqual(dirty_test.read_bytes(), dirty_content)
                self.assertEqual(index_path.read_bytes(), before_index)
                self.assertEqual(_git(self.root, "status", "--porcelain"), before_status)

    def test_emit_tail_strips_ansi_osc_newlines_and_labels_untrusted(self) -> None:
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": "/srv/people/bob"}):
            repro_verify._emit_tail(
                out,
                "head",
                "\x1b]0;pwn\x07\x1b[31mERR\x1b[0m\n::error::x\r\n/home/\x1b[0mbob/a",
            )
        text = out.getvalue()
        self.assertTrue(
            text.startswith("[repro-verify untrusted stderr tail] [head]: ERR ::error::x"),
            text,
        )
        self.assertEqual(text.count("\n"), 1)
        for bad in ("\x1b", "\x07", "\r", "pwn", "bob"):
            self.assertNotIn(bad, text)

    def test_sighup_cleans_up_and_restores_handler(self) -> None:
        if not hasattr(signal, "SIGHUP"):
            return
        old = signal.signal(signal.SIGHUP, signal.SIG_DFL)
        self.addCleanup(signal.signal, signal.SIGHUP, old)
        base, head = self.make_fix()
        before = self.snapshot()
        with self.assertRaises(ReproTerminated) as caught:
            with repro_verify._workspace(str(self.root), None, None) as root:
                create_detached_worktree(self.root, root / "H", head)
                os.kill(os.getpid(), signal.SIGHUP)
                self.fail("SIGHUP did not raise ReproTerminated")
        self.assertEqual(caught.exception.signum, signal.SIGHUP)
        self.assertFalse(root.exists())
        self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_DFL)
        self.assert_clean(before)

    def test_nohup_sighup_ign_is_preserved(self) -> None:
        if not hasattr(signal, "SIGHUP"):
            return
        old = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        self.addCleanup(signal.signal, signal.SIGHUP, old)
        with repro_verify._workspace(str(self.root), None, None):
            os.kill(os.getpid(), signal.SIGHUP)
        self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)

    def test_repro_terminated_exit_codes_in_gate_and_review(self) -> None:
        import contextlib
        from no_slop_pr.commands import gate as gate_cmd, review as review_cmd

        cases = [(ReproTerminated(), 143, "Terminated (SIGTERM).")]
        if hasattr(signal, "SIGHUP"):
            cases.append((ReproTerminated("SIGHUP", signal.SIGHUP), 128 + signal.SIGHUP, "Terminated (SIGHUP)."))
        for exc, expected, expected_msg in cases:
            with self.subTest(exc=str(exc)):
                err_g, err_r = io.StringIO(), io.StringIO()
                with contextlib.redirect_stderr(err_g), mock.patch.object(gate_cmd, "_run_gate", side_effect=exc):
                    self.assertEqual(gate_cmd.run_check_command(mock.MagicMock()), expected)
                with contextlib.redirect_stderr(err_r), mock.patch.object(review_cmd, "_run_review", side_effect=exc):
                    self.assertEqual(review_cmd.run_review_command(mock.MagicMock()), expected)
                self.assertIn(expected_msg, err_g.getvalue())
                self.assertIn(expected_msg, err_r.getvalue())

    def test_git_dir_only_resolves_real_root_from_subdirectory(self) -> None:
        from no_slop_pr.git_ops import get_repo_root

        sub = self.root / "tests"
        sub.mkdir(exist_ok=True)
        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.root / ".git")}):
            resolved = get_repo_root(str(sub), strip_git_env=True)
        self.assertEqual(Path(resolved).resolve(), self.root.resolve())


if __name__ == "__main__":
    unittest.main()
