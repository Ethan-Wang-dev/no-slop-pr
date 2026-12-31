"""Deterministic pre-flight heterogeneity, protected-path, issue-policy, and repro-tamper guards (Layer 1)."""

from __future__ import annotations

import fnmatch
import os
import shlex
from typing import Sequence

from no_slop_pr.checks import classify_file
from no_slop_pr.config import DEFAULT_PROTECTED_PATHS, VALID_ISSUE_POLICIES
from no_slop_pr.git_ops import hash_files, is_inside_repo
from no_slop_pr.models import PipelineError, TaskBrief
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
        bare = pat.rstrip("/")
        if not bare:
            return False
        return (
            norm_lower == bare
            or norm_lower.endswith(f"/{bare}")
            or norm_lower.startswith(pat)
            or f"/{pat}" in norm_lower
        )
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


def normalize_repo_rel_path(worktree_path: str, raw_path: str) -> str:
    """Validate and normalize a repo-relative path strictly inside `worktree_path`."""
    norm = _norm_rel(raw_path.strip())
    if not norm or norm.startswith("/") or ".." in norm.split("/"):
        raise PipelineError(f"Invalid repo-relative file path: {raw_path!r}")
    real_wt = os.path.realpath(worktree_path)
    full = os.path.join(real_wt, norm)
    real_full = os.path.realpath(full)
    if not is_inside_repo(real_wt, real_full) or real_full == real_wt:
        raise PipelineError(f"File path escapes worktree root: {raw_path!r}")
    return os.path.relpath(real_full, real_wt).replace("\\", "/") if os.path.lexists(full) else norm


def _is_lockable_repro_candidate(rel_path: str) -> bool:
    return classify_file(rel_path) == "test" or "repro" in os.path.basename(rel_path).lower()


def _tokenize_shell_command(command: str) -> list[str]:
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        return list(lexer)
    except ValueError:
        return command.split()


def extract_repro_file_candidates(
    repro_cmd: str,
    worktree_path: str,
    extra_files: Sequence[str] = (),
) -> list[str]:
    """Deterministically extract existing repo files to SHA-256 lock for an explicit `--repro-cmd`."""
    real_wt = os.path.realpath(worktree_path)
    locked: set[str] = set()

    for raw in extra_files:
        rel = normalize_repo_rel_path(real_wt, raw)
        full = os.path.realpath(os.path.join(real_wt, rel))
        if not os.path.isfile(full):
            raise PipelineError(f"--repro-file does not exist in worktree: {raw!r}")
        locked.add(rel)

    shell_ops = {"&&", "||", ";", "|", "&", ">", ">>", "<", "2>&1", "(", ")"}
    for tok in _tokenize_shell_command(repro_cmd):
        if not tok or tok in shell_ops:
            continue
        if tok.startswith("-"):
            if "=" not in tok:
                continue
            cand = tok.split("=", 1)[1].strip()
        else:
            cand = tok.strip()
        if not cand:
            continue
        cand = cand.split("::", 1)[0].strip()
        if not cand:
            continue

        direct_full = cand if os.path.isabs(cand) else os.path.join(real_wt, cand)
        if os.path.isfile(direct_full):
            real_direct = os.path.realpath(direct_full)
            if is_inside_repo(real_wt, real_direct) and real_direct != real_wt:
                rel = os.path.relpath(real_direct, real_wt).replace("\\", "/")
                if _is_lockable_repro_candidate(rel):
                    locked.add(rel)
            continue

        if "." in cand and "/" not in cand and "\\" not in cand:
            parts = [p for p in cand.split(".") if p]
            for k in range(len(parts), 0, -1):
                rel_guess = "/".join(parts[:k]) + ".py"
                guess_full = os.path.join(real_wt, rel_guess)
                if os.path.isfile(guess_full):
                    real_guess = os.path.realpath(guess_full)
                    if is_inside_repo(real_wt, real_guess) and real_guess != real_wt:
                        rel = os.path.relpath(real_guess, real_wt).replace("\\", "/")
                        if _is_lockable_repro_candidate(rel):
                            locked.add(rel)
                    break

    return sorted(locked)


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
