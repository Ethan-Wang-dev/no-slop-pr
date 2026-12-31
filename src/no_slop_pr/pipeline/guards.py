"""Deterministic pre-flight heterogeneity, protected-path, issue-policy, and repro-tamper guards (Layer 1)."""

from __future__ import annotations

import fnmatch
import os
from typing import Sequence

from no_slop_pr.config import DEFAULT_PROTECTED_PATHS, VALID_ISSUE_POLICIES
from no_slop_pr.git_ops import hash_files
from no_slop_pr.models import TaskBrief
from no_slop_pr.verify import extract_model_family, is_placeholder_model, normalize_model_id

UNTRUSTED_SENSITIVE_PREFIXES: tuple[str, ...] = tuple(p for p in DEFAULT_PROTECTED_PATHS if p.endswith("/"))
UNTRUSTED_SENSITIVE_FILES: frozenset[str] = frozenset(p.lower() for p in DEFAULT_PROTECTED_PATHS if not p.endswith("/"))


def check_heterogeneity(
    coder_model: str | None,
    reviewer_model: str | None,
    *,
    allow_same_model: bool = False,
) -> str | None:
    """Return an error string if coder/reviewer models fail heterogeneity requirements, else `None`."""
    for label, value in (("--coder-model", coder_model), ("--reviewer-model", reviewer_model)):
        if value is not None and (value.startswith("-") or any(c.isspace() for c in value)):
            return f"Invalid {label} {value!r}: expected a model id without whitespace or a leading '-'"

    if allow_same_model:
        return None

    if not coder_model or is_placeholder_model(coder_model):
        return (
            "--coder-model is required and must be a real model id "
            "(pass --allow-same-model only for local debugging)"
        )
    if not reviewer_model or is_placeholder_model(reviewer_model):
        return (
            "--reviewer-model is required and must be a real model id "
            "(pass --allow-same-model only for local debugging)"
        )
    if normalize_model_id(coder_model) == normalize_model_id(reviewer_model):
        return (
            f"--reviewer-model ({reviewer_model!r}) must be distinct from --coder-model ({coder_model!r}); "
            "pass --allow-same-model only for local debugging"
        )
    coder_fam = extract_model_family(coder_model)
    reviewer_fam = extract_model_family(reviewer_model)
    if coder_fam and coder_fam == reviewer_fam:
        return (
            f"--reviewer-model ({reviewer_model!r}) shares model family {coder_fam!r} with "
            f"--coder-model ({coder_model!r}); choose a different-family reviewer or pass --allow-same-model for local debugging"
        )
    return None


def _norm_rel(path: str) -> str:
    norm = path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _matches_protected_pattern(norm_lower: str, pattern: str) -> bool:
    pat = _norm_rel(pattern.strip()).lower()
    if not pat:
        return False
    if pat.endswith("/"):
        return norm_lower.startswith(pat) or f"/{pat}" in norm_lower
    if any(ch in pat for ch in ("*", "?", "[")):
        return fnmatch.fnmatch(norm_lower, pat)
    if "/" not in pat:
        return norm_lower == pat or os.path.basename(norm_lower) == pat
    return norm_lower == pat


def is_sensitive_untrusted_path(
    rel_path: str,
    *,
    protected_paths: Sequence[str] = DEFAULT_PROTECTED_PATHS,
) -> bool:
    """True when `rel_path` matches any configured protected path pattern."""
    norm = _norm_rel(rel_path).lower()
    return any(_matches_protected_pattern(norm, pat) for pat in protected_paths)


def check_untrusted_sensitive_paths(
    changed_paths: Sequence[str],
    *,
    trust: str,
    protected_paths: Sequence[str] = DEFAULT_PROTECTED_PATHS,
    allowlist: Sequence[str] = (),
) -> list[str]:
    """Return sorted protected paths touched when `trust == 'untrusted'` (empty for trusted briefs)."""
    if trust != "untrusted":
        return []
    allowed = {_norm_rel(p).lower() for p in allowlist}
    violations: list[str] = []
    for raw in changed_paths:
        norm = _norm_rel(raw)
        if norm.lower() in allowed:
            continue
        if is_sensitive_untrusted_path(norm, protected_paths=protected_paths):
            violations.append(norm)
    return sorted(set(violations))


def check_repro_tamper(
    worktree_path: str,
    locked_repro_files: dict[str, str],
    *,
    allow_repro_edit: bool = False,
) -> list[str]:
    """Return blocking descriptions for any locked reproduction file modified or deleted during Fix."""
    if allow_repro_edit or not locked_repro_files:
        return []
    current = hash_files(worktree_path, list(locked_repro_files.keys()))
    violations: list[str] = []
    for rel, expected_sha in sorted(locked_repro_files.items()):
        actual_sha = current.get(rel, "<missing>")
        if actual_sha != expected_sha:
            status = "deleted" if actual_sha == "<missing>" else "modified"
            violations.append(f"{rel} was {status} during fix")
    return violations


def is_issue_endorsed(
    brief: TaskBrief,
    *,
    issue_policy: str = "require-endorsement",
    confirmed_issue: bool = False,
) -> bool:
    """Decide whether `brief.issue_url` lifts COLD_PATH_PRECONDITIONS under the active `issue_policy`."""
    if issue_policy not in VALID_ISSUE_POLICIES:
        raise ValueError(f"Unknown issue_policy {issue_policy!r}; expected one of {', '.join(VALID_ISSUE_POLICIES)}")
    if not brief.issue_url:
        return False
    if confirmed_issue:
        return True
    if issue_policy == "always-strict":
        return False
    if issue_policy == "trust-issue":
        return True
    return brief.raw_metadata.get("maintainer_endorsed") is True
