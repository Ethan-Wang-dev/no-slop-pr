"""Deterministic temporary git repository helpers for unit tests."""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import tempfile
from typing import Any

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

FIXED_NOW = datetime.datetime(2026, 6, 15, 12, 0, 0, tzinfo=datetime.timezone.utc)


class TempGitRepo:
    """Create an isolated git repository inside a temporary directory."""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="no-slop-pr-test-")
        self.root = os.path.join(self._tmp.name, "repo")
        self.external_dir = os.path.join(self._tmp.name, "external")
        os.makedirs(self.root, exist_ok=True)
        os.makedirs(self.external_dir, exist_ok=True)

        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test Contributor")
        self.git("config", "user.email", "contributor@example.com")
        self.git("config", "commit.gpgsign", "false")

    def __enter__(self) -> TempGitRepo:
        return self

    def __exit__(self, *_: object) -> None:
        self.cleanup()

    def cleanup(self) -> None:
        self._tmp.cleanup()

    def git(self, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", self.root, *args],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}"
            )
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
    """Return a valid slim review receipt dict for `FIXED_NOW`."""
    receipt: dict[str, Any] = {
        "head_sha": head_sha,
        "verdict": "SHIP",
        "author_model": "model-alpha-1",
        "reviewer_model": "model-beta-2",
        "checked_at": (FIXED_NOW - datetime.timedelta(minutes=20))
        .isoformat()
        .replace("+00:00", "Z"),
        "niche_preconditions": [],
        "evidence_refs": ["tests/test_app.py::test_fix (failed on main, passes on branch)"],
    }
    receipt.update(overrides)
    return receipt
