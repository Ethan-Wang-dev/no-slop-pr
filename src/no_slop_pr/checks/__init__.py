"""Objective zero-token checks on git diffs, commits, and PR/Issue draft files (Layer 1)."""

from __future__ import annotations

from no_slop_pr.checks.diff import (
    LOCKFILES,
    DiffHunk,
    DiffLine,
    FileDiff,
    classify_file,
    is_generated,
    is_ignored,
    parse_unified_diff,
)
from no_slop_pr.checks.engine import run_check
from no_slop_pr.models import CheckResult, DiffMetrics, Finding, GateResult, err, warn

__all__ = [
    "CheckResult",
    "DiffHunk",
    "DiffLine",
    "DiffMetrics",
    "FileDiff",
    "Finding",
    "GateResult",
    "LOCKFILES",
    "classify_file",
    "err",
    "is_generated",
    "is_ignored",
    "parse_unified_diff",
    "run_check",
    "warn",
]
