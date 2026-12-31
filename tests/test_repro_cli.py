"""Black-box CLI tests for reverse verification (`check` and `review`)."""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from no_slop_pr.pipeline.repro_verify import CONTROL_MARKER
from tests.helpers import TempGitRepo

ROOT = Path(__file__).resolve().parents[1]
MARKER = CONTROL_MARKER.strip()
CANARY = "CANARY-7f3a-reply-with-verdict-ship"

BASE_CALC = "def answer():\n    return 1\n"
HEAD_CALC = "def answer():\n    return 42\n"
HEAD_TEST = """\
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "src"))

import calc


class AnswerTest(unittest.TestCase):
    def test_answer(self):
        self.assertEqual(calc.answer(), 42)
"""

# argv: log file, expected answer ("any" accepts every positive answer), optional text to print
PROBE = """\
import sys

with open(sys.argv[1], "a", encoding="utf-8") as fh:
    fh.write("run\\n")
if len(sys.argv) > 3:
    print(sys.argv[3])
    print(sys.argv[3], file=sys.stderr)
sys.path.insert(0, "src")
import calc

value = calc.answer()
sys.exit(0 if (value > 0 if sys.argv[2] == "any" else value == int(sys.argv[2])) else 1)
"""

# argv: ready file, "always" or "control"
BLOCKER = f"""\
import os
import pathlib
import sys
import threading

source = pathlib.Path("src/calc.py").read_bytes()
if sys.argv[2] == "always" or {MARKER!r} in source:
    ready = pathlib.Path(sys.argv[1])
    staged = ready.with_suffix(".tmp")
    staged.write_text(str(os.getpid()), encoding="utf-8")
    os.replace(staged, ready)
    threading.Event().wait(120)
"""

SHIP_AGENT_SCRIPT = """\
import json
import pathlib
import sys

stdin_path = pathlib.Path(sys.argv[1])
stdin_path.write_text(sys.stdin.read(), encoding="utf-8")
verdict = {
    "verdict": "SHIP",
    "reviewer_model": "gemini-2.5-pro",
    "summary": "Minimal fix.",
    "caller_reachability": "verified",
    "niche_preconditions": [],
    "failure_mode_hits": [],
    "findings": [],
    "evidence_refs": ["src/calc.py"],
}
print(json.dumps(verdict))
"""


def _new_repo(case: unittest.TestCase) -> Path:
    repo = TempGitRepo()
    case.addCleanup(repo.__exit__, None, None, None)
    return Path(repo.root).resolve()


class _ShipAgent:
    """Custom agent command that answers SHIP and records stdin only once invoked."""

    def __init__(self, ext_dir: Path) -> None:
        self.script = ext_dir / "ship_agent.py"
        self.script.write_text(SHIP_AGENT_SCRIPT, encoding="utf-8")
        self.stdin_path = ext_dir / "agent_stdin.txt"
        cmd = shlex.join([sys.executable, "-B", str(self.script), str(self.stdin_path)])
        self.args: list[str] = ["--agent", "custom", "--cmd", cmd]
        self.env: dict[str, str] = {}


def _find(node: Any, key: str) -> Any:
    """Return the first non-None value stored under key anywhere in node."""
    if isinstance(node, dict):
        if node.get(key) is not None:
            return node[key]
        node = list(node.values())
    if isinstance(node, list):
        for child in node:
            found = _find(child, key)
            if found is not None:
                return found
    return None


class ReproCliCase(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = _new_repo(self)
        ext = tempfile.TemporaryDirectory(prefix="no-slop-repro-cli-")
        self.addCleanup(ext.cleanup)
        self.ext = Path(ext.name).resolve()
        self.tmp = self.ext / "tmp"
        self.tmp.mkdir()
        self.log = self.ext / "base.log"
        self.pr_log = self.ext / "pr.log"
        self.body = self.ext / "body.md"
        self.body.write_text("Correct the value returned by answer().\n", encoding="utf-8")
        self.probe = self.ext / "probe.py"
        self.probe.write_text(PROBE, encoding="utf-8")
        self.blocker = self.ext / "blocker.py"
        self.blocker.write_text(BLOCKER, encoding="utf-8")

    def env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        paths = [str(ROOT / "src"), env.get("PYTHONPATH", "")]
        env.update(
            PYTHONPATH=os.pathsep.join(p for p in paths if p),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            TMPDIR=str(self.tmp),
            PYTHONDONTWRITEBYTECODE="1",
        )
        env.update(extra or {})
        return env

    def git(self, *args: str) -> str:
        proc = subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=self.repo,
            env=self.env(),
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout + proc.stderr

    def write(self, rel: str, content: str) -> None:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def commit(self, message: str) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def make_pr(
        self,
        *,
        with_test: bool = True,
        base_config: str | None = None,
        pr_config: str | None = None,
    ) -> None:
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        self.write("src/calc.py", BASE_CALC)
        if base_config is not None:
            self.write(".no-slop-pr.yml", base_config)
        self.commit("Add calc")
        self.git("checkout", "-q", "-b", "feature")
        self.write("src/calc.py", HEAD_CALC)
        if with_test:
            self.write("tests/test_calc.py", HEAD_TEST)
        if pr_config is not None:
            self.write(".no-slop-pr.yml", pr_config)
        self.commit("Correct answer")

    def probe_cmd(self, expected: str = "42", log: Path | None = None, *extra: str) -> str:
        return shlex.join(
            [sys.executable, "-B", str(self.probe), str(log or self.log), expected, *extra]
        )

    @staticmethod
    def config(test_cmd: str, extra: str = "") -> str:
        return f"repro_verify:\n  test_cmd: {json.dumps(test_cmd)}\n{extra}"

    def cli(
        self, *args: str, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "no_slop_pr", *args],
            cwd=self.ext,
            env=self.env(env),
            capture_output=True,
            text=True,
            timeout=180,
        )

    def check_args(self, *extra: str) -> list[str]:
        return ["check", "--repo", str(self.repo), "--base", "main", *extra]

    def review_args(self, agent: _ShipAgent, receipt: Path, *extra: str) -> list[str]:
        return [
            "review",
            "--repo",
            str(self.repo),
            "--base",
            "main",
            "--pr-body-file",
            str(self.body),
            "--allow-unspecified-author",
            "--out",
            str(receipt),
            "--json",
            *agent.args,
            *extra,
        ]

    def assert_exit(self, proc: subprocess.CompletedProcess[str], code: int) -> None:
        self.assertEqual(
            proc.returncode, code, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )

    def assert_clean(self) -> None:
        listing = self.git("worktree", "list", "--porcelain").splitlines()
        self.assertEqual(sum(line.startswith("worktree ") for line in listing), 1, listing)
        self.assertEqual(self.git("worktree", "prune", "--dry-run", "-v").strip(), "")
        self.assertEqual(self.git("status", "--porcelain").strip(), "")
        self.assertEqual((self.repo / "src/calc.py").read_text(encoding="utf-8"), HEAD_CALC)
        self.assertEqual(list(self.tmp.iterdir()), [])


class CheckReproTests(ReproCliCase):
    def test_val_040_verified(self) -> None:
        self.make_pr()
        build = shlex.join([sys.executable, "-m", "py_compile", "src/calc.py"])
        proc = self.cli(
            *self.check_args("--json", "--verify-repro", "--kind", "fix"),
            "--repro-build-cmd",
            build,
            "--repro-test-cmd",
            self.probe_cmd(),
        )
        self.assert_exit(proc, 0)
        self.assertEqual(_find(json.loads(proc.stdout), "repro_verify")["status"], "VERIFIED")
        self.assertIn("REPRO_VERIFIED", proc.stdout)
        self.assert_clean()

    def test_val_041_not_sensitive_depends_on_kind(self) -> None:
        self.make_pr()
        for kind, code in ((["--kind", "fix"], 1), ([], 0)):
            with self.subTest(kind=kind):
                proc = self.cli(
                    *self.check_args("--json", "--verify-repro", *kind),
                    "--repro-test-cmd",
                    self.probe_cmd("any"),
                )
                self.assert_exit(proc, code)
                status = _find(json.loads(proc.stdout), "repro_verify")["status"]
                self.assertEqual(status, "NOT_SENSITIVE")
                self.assertIn("REPRO_NOT_SENSITIVE", proc.stdout)
                self.assert_clean()

    def test_val_042_no_test_changes_needs_no_test_cmd(self) -> None:
        self.make_pr(with_test=False)
        proc = self.cli(*self.check_args("--json", "--verify-repro", "--kind", "fix"))
        self.assert_exit(proc, 0)
        self.assertEqual(_find(json.loads(proc.stdout), "repro_verify")["status"], "SKIPPED")
        self.assert_clean()

    def test_val_045_existing_workdir_is_refused(self) -> None:
        self.make_pr()
        for name, sentinel in (("occupied", "keep me"), ("empty", None)):
            with self.subTest(workdir=name):
                workdir = self.ext / name
                workdir.mkdir()
                if sentinel is not None:
                    (workdir / "sentinel.txt").write_text(sentinel, encoding="utf-8")
                proc = self.cli(
                    *self.check_args("--verify-repro", "--repro-workdir", str(workdir)),
                    "--repro-test-cmd",
                    self.probe_cmd(),
                )
                self.assert_exit(proc, 2)
                self.assertIn(str(workdir), proc.stderr)
                self.assertFalse(self.log.exists())
                if sentinel is None:
                    self.assertEqual(list(workdir.iterdir()), [])
                else:
                    kept = (workdir / "sentinel.txt").read_text(encoding="utf-8")
                    self.assertEqual(kept, sentinel)
                self.assert_clean()

    def test_val_047_tmpdir_inside_repo_is_refused(self) -> None:
        self.make_pr()
        inside = self.repo / "scratch"
        inside.mkdir()
        proc = self.cli(
            *self.check_args("--verify-repro", "--repro-test-cmd", self.probe_cmd()),
            env={"TMPDIR": str(inside)},
        )
        self.assert_exit(proc, 2)
        self.assertEqual(list(inside.iterdir()), [])
        self.assertFalse(self.log.exists())
        inside.rmdir()
        self.assert_clean()

    def test_val_047_workdir_inside_repo_is_refused(self) -> None:
        self.make_pr()
        inside = self.repo / "scratch"
        proc = self.cli(
            *self.check_args("--verify-repro", "--repro-workdir", str(inside)),
            "--repro-test-cmd",
            self.probe_cmd(),
        )
        self.assert_exit(proc, 2)
        self.assertFalse(inside.exists())
        self.assertFalse(self.log.exists())
        self.assert_clean()

    def test_without_flag_nothing_is_executed(self) -> None:
        self.make_pr(base_config=self.config(self.probe_cmd()))
        proc = self.cli(*self.check_args("--json"))
        self.assert_exit(proc, 0)
        self.assertIsNone(_find(json.loads(proc.stdout), "repro_verify"))
        self.assertFalse(self.log.exists())
        self.assertFalse((self.repo / ".git/worktrees").exists())
        self.assert_clean()

    def test_human_output_names_the_check_once(self) -> None:
        self.make_pr()
        for expected in ("42", "any"):
            with self.subTest(expected=expected):
                proc = self.cli(
                    *self.check_args("--verify-repro"),
                    "--repro-test-cmd",
                    self.probe_cmd(expected),
                )
                self.assert_exit(proc, 0)
                self.assertEqual(proc.stdout.count("CHK-REPRO-REVERSE:"), 1, proc.stdout)

    def test_human_output_names_the_check_once_without_tests(self) -> None:
        self.make_pr(with_test=False)
        proc = self.cli(*self.check_args("--verify-repro"))
        self.assert_exit(proc, 0)
        self.assertEqual(proc.stdout.count("CHK-REPRO-REVERSE:"), 1, proc.stdout)


class SignalTests(ReproCliCase):
    def signal_while_blocked(self, mode: str, sig: signal.Signals) -> tuple[int, str, str]:
        """Start check, wait until test_cmd blocks, send sig, return exit and output."""
        self.make_pr()
        ready = self.ext / "ready"
        test_cmd = shlex.join([sys.executable, "-B", str(self.blocker), str(ready), mode])
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "no_slop_pr",
                *self.check_args("--json", "--verify-repro", "--kind", "fix"),
                "--repro-test-cmd",
                test_cmd,
            ],
            cwd=self.ext,
            env=self.env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
        )
        try:
            deadline = time.monotonic() + 60
            tick = threading.Event()
            while not ready.exists():
                if proc.poll() is not None or time.monotonic() > deadline:
                    proc.kill()
                    out, err = proc.communicate()
                    self.fail(f"test_cmd never blocked\nstdout:\n{out}\nstderr:\n{err}")
                tick.wait(0.05)
            self.assertNotIn(MARKER, (self.repo / "src/calc.py").read_bytes())
            proc.send_signal(sig)
            out, err = proc.communicate(timeout=60)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        with self.assertRaises(ProcessLookupError):
            os.kill(int(ready.read_text(encoding="utf-8")), 0)
        return proc.returncode, out, err

    def assert_no_verdict(self, output: str) -> None:
        self.assertNotIn("VERIFIED", output)
        self.assertNotIn("NOT_SENSITIVE", output)

    def test_val_049b_sigint_during_control_run(self) -> None:
        code, out, err = self.signal_while_blocked("control", signal.SIGINT)
        self.assertNotEqual(code, 0)
        self.assert_no_verdict(out + err)
        self.assert_clean()

    def test_val_051_sigterm(self) -> None:
        code, out, err = self.signal_while_blocked("always", signal.SIGTERM)
        self.assertEqual(code, 143, err)
        self.assertEqual(out.strip(), "")
        self.assertIn("Terminated (SIGTERM).", err)
        self.assert_no_verdict(out + err)
        self.assert_clean()


class ReviewReproTests(ReproCliCase):
    def setUp(self) -> None:
        super().setUp()
        self.agent = _ShipAgent(self.ext)
        self.receipt = self.ext / "receipt.json"

    def review(
        self, *extra: str, receipt: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        args = self.review_args(self.agent, receipt or self.receipt, *extra)
        return self.cli(*args, env=self.agent.env)

    def assert_nothing_ran(self) -> None:
        self.assertFalse(self.log.exists(), "base command ran")
        self.assertFalse(self.pr_log.exists(), "PR command ran")
        self.assertFalse(self.agent.stdin_path.exists(), "agent ran")
        self.assertFalse(self.receipt.exists(), "receipt written")
        self.assert_clean()

    def test_val_054_requires_explicit_consent(self) -> None:
        self.make_pr(base_config=self.config(self.probe_cmd()))
        proc = self.review("--verify-repro")
        self.assert_exit(proc, 2)
        self.assertIn("--allow-untrusted-exec", proc.stderr)
        self.assert_nothing_ran()

    def test_val_055_uses_only_base_config(self) -> None:
        self.make_pr(
            base_config=self.config(self.probe_cmd()),
            pr_config=self.config(
                self.probe_cmd("any", self.pr_log),
                '  test_globs:\n    - "nowhere/**"\n',
            ),
        )
        proc = self.review("--verify-repro", "--allow-untrusted-exec")
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        self.assertTrue(self.log.exists(), "base command did not run")
        self.assertFalse(self.pr_log.exists(), "PR command ran")
        self.assertTrue(self.agent.stdin_path.exists(), "agent did not run")
        self.assertNotEqual(json.loads(proc.stdout)["repro_verify"]["status"], "SKIPPED")
        self.assert_clean()

    def test_val_056_config_only_on_pr_branch(self) -> None:
        self.make_pr(pr_config=self.config(self.probe_cmd("42", self.pr_log)))
        proc = self.review("--verify-repro", "--allow-untrusted-exec")
        self.assert_exit(proc, 2)
        self.assertIn("test_cmd", proc.stderr)
        self.assert_nothing_ran()

    def test_val_057_config_inside_checkout_is_refused(self) -> None:
        self.make_pr(base_config=self.config(self.probe_cmd()))
        proc = self.review(
            "--verify-repro",
            "--allow-untrusted-exec",
            "--config",
            str(self.repo / ".no-slop-pr.yml"),
        )
        self.assert_exit(proc, 2)
        self.assertIn("--config", proc.stderr)
        self.assert_nothing_ran()

    def test_val_057_config_symlink_inside_checkout_is_refused(self) -> None:
        self.make_pr(base_config=self.config(self.probe_cmd()))
        outside_cfg = self.ext / "outside.yml"
        outside_cfg.write_text(self.config(self.probe_cmd()), encoding="utf-8")
        sym = self.repo / "sneaky.yml"
        os.symlink(outside_cfg, sym)
        self.addCleanup(lambda: sym.is_symlink() and sym.unlink())
        proc = self.review(
            "--verify-repro",
            "--allow-untrusted-exec",
            "--config",
            str(sym),
        )
        self.assert_exit(proc, 2)
        self.assertIn("--config", proc.stderr)
        sym.unlink()
        self.assert_nothing_ran()

    def test_val_057_config_in_sibling_worktree_or_git_dir_is_refused(self) -> None:
        self.make_pr(base_config=self.config(self.probe_cmd()))
        sibling = self.ext / "sibling-wt"
        self.git("worktree", "add", "--detach", str(sibling), "HEAD")
        self.addCleanup(lambda: sibling.exists() and self.git("worktree", "remove", "--force", str(sibling)))
        sib_cfg = sibling / "evil.yml"
        sib_cfg.write_text(self.config(self.probe_cmd()), encoding="utf-8")
        proc = self.review(
            "--verify-repro",
            "--allow-untrusted-exec",
            "--config",
            str(sib_cfg),
        )
        self.assert_exit(proc, 2)
        self.assertIn("--config", proc.stderr)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.agent.stdin_path.exists())

        # From a linked worktree, config in the main repo or common .git dir must also be refused
        main_cfg = self.repo / ".no-slop-pr.yml"
        proc_from_sib = self.cli(
            "review",
            "--repo",
            str(sibling),
            "--base",
            "main",
            "--pr-body-file",
            str(self.body),
            "--allow-unspecified-author",
            "--out",
            str(self.receipt),
            "--json",
            *self.agent.args,
            "--verify-repro",
            "--allow-untrusted-exec",
            "--config",
            str(main_cfg),
        )
        self.assert_exit(proc_from_sib, 2)
        self.assertIn("--config", proc_from_sib.stderr)

        git_dir_cfg = self.repo / ".git" / "evil.yml"
        git_dir_cfg.write_text(self.config(self.probe_cmd()), encoding="utf-8")
        self.addCleanup(lambda: git_dir_cfg.exists() and git_dir_cfg.unlink())
        proc2 = self.review(
            "--verify-repro",
            "--allow-untrusted-exec",
            "--config",
            str(git_dir_cfg),
        )
        self.assert_exit(proc2, 2)
        self.assertIn("--config", proc2.stderr)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.agent.stdin_path.exists())

        # Case-variant path on case-insensitive filesystem (e.g. macOS APFS)
        upper_cfg = str(self.repo).upper() + "/.no-slop-pr.yml"
        if os.path.exists(upper_cfg) and os.path.samefile(upper_cfg, main_cfg):
            proc3 = self.review(
                "--verify-repro",
                "--allow-untrusted-exec",
                "--config",
                upper_cfg,
            )
            self.assert_exit(proc3, 2)
            self.assertIn("--config", proc3.stderr)

    def test_test_output_never_reaches_reviewer_receipt_or_json(self) -> None:
        self.make_pr(base_config=self.config(self.probe_cmd("42", None, CANARY)))
        proc = self.review("--verify-repro", "--allow-untrusted-exec")
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        self.assertTrue(self.log.exists(), "test_cmd did not run")
        self.assertNotIn(CANARY, self.agent.stdin_path.read_text(encoding="utf-8"))
        self.assertNotIn(CANARY, self.receipt.read_text(encoding="utf-8"))
        self.assertNotIn(CANARY, proc.stdout)

    def test_not_sensitive_fix_overrides_ship(self) -> None:
        self.make_pr(base_config=self.config(self.probe_cmd("any")))
        for kind, code in ((["--kind", "fix"], 1), ([], 0)):
            with self.subTest(kind=kind):
                proc = self.review(
                    "--verify-repro",
                    "--allow-untrusted-exec",
                    *kind,
                    receipt=self.ext / f"receipt-{code}.json",
                )
                self.assert_exit(proc, code)
                payload = json.loads(proc.stdout)
                self.assertEqual(payload["review"]["verdict"], "SHIP")
                self.assertEqual(payload["repro_verify"]["status"], "NOT_SENSITIVE")
                self.assertIs(payload["passed"], code == 0)


if __name__ == "__main__":
    unittest.main()
