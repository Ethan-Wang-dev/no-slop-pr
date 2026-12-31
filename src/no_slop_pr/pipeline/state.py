"""Off-repo checkpoint persistence, run IDs, and `--resume` validation (Layer 1)."""

from __future__ import annotations

import datetime
import json
import os
import re
import secrets
import tempfile
from typing import Any

from no_slop_pr.git_ops import GitError, get_current_branch, get_repo_root, is_inside_repo
from no_slop_pr.models import RESUMABLE_CHECKPOINT_PHASES, TERMINAL_RUN_PHASES, PipelineError, RunState

STATE_FILENAME = "state.json"
BRIEF_FILENAME = "brief.json"
LOGS_DIRNAME = "logs"
HYDRATED_CONTEXT_FILENAME = "hydrated-context.md"

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def slugify(text: str, max_len: int = 24) -> str:
    """Convert a title into a concise lowercase ASCII slug suitable for branch and directory names."""
    slug = _NON_ALNUM_RE.sub("-", text.lower()).strip("-")
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip("-")
    return slug or "task"


def generate_run_id(title: str, *, now: datetime.datetime | None = None) -> str:
    ts = (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y%m%d-%H%M%S")
    return f"{ts}-{slugify(title, max_len=20)}-{secrets.token_hex(3)}"


def default_branch_name(title: str, run_id: str) -> str:
    short_id = run_id.rsplit("-", 1)[-1][:8] or secrets.token_hex(3)
    return f"no-slop-pr/{slugify(title, max_len=28)}-{short_id}"


def validate_off_repo_dir(repo_root: str, path: str, label: str) -> str:
    """Ensure a state or worktree directory resolves strictly outside `repo_root`."""
    real_repo = os.path.realpath(repo_root)
    real_target = os.path.realpath(path)
    if is_inside_repo(real_repo, real_target):
        raise PipelineError(f"{label} must be outside the repository worktree: {path}")
    return real_target


def default_state_dir(repo_root: str, run_id: str) -> str:
    real_tmp = os.path.realpath(tempfile.gettempdir())
    real_repo = os.path.realpath(repo_root)
    if is_inside_repo(real_repo, real_tmp):
        raise PipelineError(
            f"System temp dir {real_tmp} is inside the repository worktree; pass --state-dir outside the repo"
        )
    return os.path.join(real_tmp, "no-slop-pr-runs", run_id)


def atomic_write_text(path: str, content: str) -> str:
    """Atomically write UTF-8 text via sibling temp file + `os.replace`."""
    parent = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".tmp-", suffix=".part")
    except OSError as exc:
        raise PipelineError(f"Unable to prepare write to {path}: {exc}") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException as exc:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        if isinstance(exc, OSError):
            raise PipelineError(f"Unable to write {path}: {exc}") from exc
        raise
    return path


def sanitize_utf8_text(text: str) -> str:
    """Replace lone UTF-16 surrogates so text is guaranteed valid UTF-8."""
    return text.encode("utf-8", errors="replace").decode("utf-8")


def sanitize_json_value(value: Any) -> Any:
    """Recursively sanitize strings inside JSON-serializable data so lone surrogates never persist."""
    if isinstance(value, str):
        return sanitize_utf8_text(value)
    if isinstance(value, list):
        return [sanitize_json_value(item) for item in value]
    if isinstance(value, dict):
        return {
            (sanitize_utf8_text(k) if isinstance(k, str) else k): sanitize_json_value(v)
            for k, v in value.items()
        }
    return value


def save_state(state_dir: str, state: RunState) -> str:
    """Persist `state.json` (and initial `brief.json`) atomically inside `state_dir`."""
    try:
        os.makedirs(os.path.join(state_dir, LOGS_DIRNAME), exist_ok=True)
    except OSError as exc:
        raise PipelineError(f"Unable to create state directory {state_dir}: {exc}") from exc
    brief_path = os.path.join(state_dir, BRIEF_FILENAME)
    if not os.path.exists(brief_path):
        atomic_write_text(brief_path, json.dumps(sanitize_json_value(state.brief.to_dict()), indent=2) + "\n")
    state_path = os.path.join(state_dir, STATE_FILENAME)
    return atomic_write_text(state_path, json.dumps(sanitize_json_value(state.to_dict()), indent=2) + "\n")


def load_state(path: str) -> tuple[str, RunState]:
    """Load `(state_dir, RunState)` from either a checkpoint directory or its `state.json` path."""
    resolved = os.path.realpath(path)
    if os.path.isdir(resolved):
        state_dir = resolved
        state_file = os.path.join(resolved, STATE_FILENAME)
    else:
        state_file = resolved
        state_dir = os.path.dirname(resolved)
    if not os.path.isfile(state_file):
        raise PipelineError(f"Checkpoint state file not found: {state_file}")
    try:
        with open(state_file, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        raise PipelineError(f"Failed to read checkpoint {state_file}: {exc}") from exc
    try:
        state = RunState.from_dict(raw)
    except ValueError as exc:
        raise PipelineError(f"Invalid checkpoint {state_file}: {exc}") from exc
    return state_dir, state


def is_budget_exceeded_stop(state: RunState) -> bool:
    """True when `state` paused cleanly due to a configurable token/cost budget stop."""
    return state.phase == "escalated" and (state.stop_reason or "").startswith("BUDGET_EXCEEDED")


def effective_resume_phase(state: RunState) -> str:
    """Return the active checkpoint phase to resume from (resolving `BUDGET_EXCEEDED` escalations)."""
    if not is_budget_exceeded_stop(state):
        return state.phase
    if state.last_completed_phase in RESUMABLE_CHECKPOINT_PHASES:
        return state.last_completed_phase
    # Fallback inference if last_completed_phase was omitted in an externally edited state.json
    if (
        state.review_receipt_path
        and state.coder_summary
        and state.attempts
        and state.attempts[-1].head_sha
    ):
        return "verified"
    if state.attempts:
        return "fixing"
    if state.worktree_path and (state.repro_command or state.run_options.get("skip_repro")):
        return "reproduced"
    if state.worktree_path:
        return "isolated"
    if state.triage_receipt_path or state.run_options.get("skip_triage"):
        return "triaged"
    return "init"


def validate_resumable_state(
    state: RunState,
    *,
    expected_repo_root: str | None = None,
    allow_missing_repro: bool = False,
) -> None:
    """Verify a loaded checkpoint belongs to the target repo and still has a valid worktree when required."""
    if state.phase in TERMINAL_RUN_PHASES and not is_budget_exceeded_stop(state):
        raise PipelineError(
            f"Cannot resume run {state.run_id!r} in terminal phase {state.phase!r}"
            + (f" (stop_reason={state.stop_reason})" if state.stop_reason else "")
        )
    resume_phase = effective_resume_phase(state)
    try:
        actual_repo = get_repo_root(state.repo_root)
    except GitError as exc:
        raise PipelineError(f"Checkpoint repo_root is no longer a valid git repo: {exc}") from exc
    if expected_repo_root is not None:
        real_expected = get_repo_root(expected_repo_root)
        if actual_repo != real_expected:
            raise PipelineError(
                f"Checkpoint repo_root ({actual_repo}) does not match --repo ({real_expected})"
            )
    if resume_phase in ("isolated", "reproduced", "fixing", "verified"):
        if not state.worktree_path or not os.path.isdir(state.worktree_path):
            raise PipelineError(
                f"Checkpoint worktree does not exist for phase {resume_phase!r}: {state.worktree_path!r}"
            )
        validate_off_repo_dir(actual_repo, state.worktree_path, "Checkpoint worktree_path")
        try:
            wt_root = get_repo_root(state.worktree_path)
            wt_branch = get_current_branch(state.worktree_path)
        except GitError as exc:
            raise PipelineError(f"Checkpoint worktree is invalid: {exc}") from exc
        if wt_root != os.path.realpath(state.worktree_path):
            raise PipelineError(f"Checkpoint worktree path is not a worktree root: {state.worktree_path}")
        if state.branch_name and wt_branch != state.branch_name:
            raise PipelineError(
                f"Checkpoint worktree branch mismatch: expected {state.branch_name!r}, found {wt_branch!r}"
            )
    if resume_phase in ("reproduced", "fixing", "verified") and not allow_missing_repro:
        if not state.repro_command or not state.repro_command.strip():
            raise PipelineError(f"Checkpoint in phase {resume_phase!r} is missing repro_command")
