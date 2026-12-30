"""Deterministic temporary git repository helpers for unit tests."""

from __future__ import annotations

import datetime
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any
from unittest import mock

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

FIXED_NOW = datetime.datetime(2026, 6, 15, 12, 0, 0, tzinfo=datetime.timezone.utc)


class TempGitRepo:
    def __init__(self, extra_init_args: tuple[str, ...] = ()) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="no-slop-pr-test-")
        self.root = os.path.join(self._tmp.name, "repo")
        self.external_dir = os.path.join(self._tmp.name, "external")
        os.makedirs(self.root, exist_ok=True)
        os.makedirs(self.external_dir, exist_ok=True)

        self.git("init", "-b", "main", *extra_init_args)
        self.git("config", "user.name", "Test Contributor")
        self.git("config", "user.email", "contributor@example.com")
        self.git("config", "commit.gpgsign", "false")

    def __enter__(self) -> TempGitRepo:
        return self

    def __exit__(self, *_: object) -> None:
        self._tmp.cleanup()

    def git(self, *args: str) -> str:
        proc = subprocess.run(["git", "-C", self.root, *args], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}")
        return proc.stdout.strip()

    def write(self, rel_path: str, content: str) -> str:
        full = os.path.join(self.root, rel_path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(content)
        return full

    def write_bytes(self, rel_path: str, data: bytes) -> str:
        full = os.path.join(self.root, rel_path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(data)
        return full

    def delete(self, rel_path: str) -> None:
        os.remove(os.path.join(self.root, rel_path))

    def commit(self, message: str = "chore: commit") -> str:
        self.git("add", "-A")
        self.git("commit", "-m", message)
        return self.head_sha()

    def checkout_new(self, branch: str) -> None:
        self.git("checkout", "-b", branch)

    def head_sha(self) -> str:
        return self.git("rev-parse", "HEAD")

    def write_external(self, name: str, content: str) -> str:
        path = os.path.join(self.external_dir, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        return path

    def write_receipt(self, data: dict[str, Any], name: str = "receipt.json") -> str:
        return self.write_external(name, json.dumps(data, indent=2))


def make_receipt(head_sha: str, **overrides: Any) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "head_sha": head_sha,
        "verdict": "SHIP",
        "author_model": "claude-opus-5",
        "reviewer_model": "gemini-2.5-pro",
        "checked_at": (FIXED_NOW - datetime.timedelta(minutes=20)).isoformat().replace("+00:00", "Z"),
        "niche_preconditions": [],
        "evidence_refs": ["tests/test_app.py::test_fix (failed on main, passes on branch)"],
    }
    receipt.update(overrides)
    return receipt


class FakeAgentBin:
    """Isolated temporary PATH directory containing `git` and executable stub agent CLIs."""

    def __init__(self, prefix: str = "no-slop-pr-bin-") -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix=prefix)
        self.path = self._tmp.name
        os.symlink(shutil.which("git") or "git", os.path.join(self.path, "git"))
        self._env = mock.patch.dict(os.environ, {"PATH": self.path})
        self._env.start()

    def close(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def stub(self, name: str, stdout: str, *, code: int = 0, pre: str = "", stderr: str = "stub stderr\n") -> str:
        path, log_path = os.path.join(self.path, name), os.path.join(self.path, f"{name}.log")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                f"#!{sys.executable}\nimport json, sys\n{pre}data = sys.stdin.read()\n"
                f"with open({log_path!r}, 'w') as fh:\n    json.dump({{'argv': sys.argv[1:], 'stdin': data}}, fh)\n"
                f"sys.stderr.write({stderr!r})\nsys.stdout.write({stdout!r})\nsys.exit({code})\n"
            )
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        return path

    def log(self, name: str) -> dict[str, Any] | None:
        log_path = os.path.join(self.path, f"{name}.log")
        if not os.path.exists(log_path):
            return None
        with open(log_path, encoding="utf-8") as fh:
            return json.load(fh)
