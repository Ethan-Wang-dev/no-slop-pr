"""Safe git subprocess wrappers for inspecting repository diffs and metadata."""

from __future__ import annotations

from dataclasses import dataclass
import os
import subprocess


class GitError(RuntimeError):
    """Raised when a required git inspection command fails."""


@dataclass(frozen=True)
class FileStat:
    path: str
    added: int | None
    deleted: int | None
    is_binary: bool


@dataclass(frozen=True)
class CommitInfo:
    sha: str
    message: str


def run_git(repo: str, args: list[str]) -> tuple[int, str, str]:
    """Run a git command inside `repo` without invoking a shell."""
    try:
        proc = subprocess.run(
            ["git", "-C", repo, *args],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
    except FileNotFoundError as exc:
        raise GitError("git executable not found in PATH") from exc
    except OSError as exc:
        raise GitError(f"Failed to execute git in {repo}: {exc}") from exc
    return proc.returncode, proc.stdout, proc.stderr


def get_repo_root(path: str) -> str:
    """Resolve the git worktree top-level directory for `path`."""
    if not os.path.exists(path):
        raise GitError(f"Repository path does not exist: {path}")
    target = path if os.path.isdir(path) else os.path.dirname(os.path.abspath(path))
    rc, out, err = run_git(target, ["rev-parse", "--show-toplevel"])
    if rc != 0 or not out.strip():
        raise GitError(f"Not a git repository: {path} ({err.strip()})")
    return os.path.realpath(out.strip())


def get_hook_path(repo: str, hook_name: str = "pre-push") -> str:
    """Resolve the effective git hook path (respects worktrees and `core.hooksPath`)."""
    rc, out, err = run_git(repo, ["rev-parse", "--git-path", f"hooks/{hook_name}"])
    if rc != 0 or not out.strip():
        raise GitError(f"Unable to locate git hook path: {err.strip()}")
    raw = out.strip()
    if os.path.isabs(raw):
        return raw
    return os.path.normpath(os.path.join(repo, raw))


def get_head_sha(repo: str) -> str:
    """Return the full 40-character HEAD commit SHA."""
    rc, out, err = run_git(repo, ["rev-parse", "--verify", "HEAD^{commit}"])
    if rc != 0 or not out.strip():
        raise GitError(f"Unable to resolve HEAD commit: {err.strip()}")
    return out.strip()


def get_current_branch(repo: str) -> str:
    """Return the current branch name, or `'HEAD'` when detached."""
    rc, out, err = run_git(repo, ["rev-parse", "--abbrev-ref", "HEAD"])
    if rc != 0 or not out.strip():
        raise GitError(f"Unable to resolve current branch: {err.strip()}")
    return out.strip()


def get_dirty_tracked_files(repo: str) -> list[str]:
    """Return paths of tracked files with uncommitted modifications."""
    rc, out, err = run_git(repo, ["status", "--porcelain", "--untracked-files=no"])
    if rc != 0:
        raise GitError(f"Unable to inspect git status: {err.strip()}")
    dirty: list[str] = []
    for line in out.splitlines():
        if len(line) >= 4:
            dirty.append(line[3:].strip())
    return dirty


def _ref_exists(repo: str, ref: str) -> bool:
    rc, _, _ = run_git(repo, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"])
    return rc == 0


def detect_base_ref(repo: str, explicit_base: str | None = None) -> str:
    """Resolve and verify the base ref to diff against."""
    if explicit_base:
        if not _ref_exists(repo, explicit_base):
            raise GitError(f"Base ref not found: {explicit_base!r}")
        return explicit_base

    rc, sym_out, _ = run_git(
        repo, ["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"]
    )
    candidates: list[str] = []
    if rc == 0 and sym_out.strip():
        candidates.append(sym_out.strip())
    for fallback in ("origin/main", "origin/master", "main", "master"):
        if fallback not in candidates:
            candidates.append(fallback)

    for candidate in candidates:
        if _ref_exists(repo, candidate):
            return candidate

    raise GitError(
        "Unable to auto-detect base ref (tried origin/HEAD, origin/main, origin/master, main, master); pass --base <ref>"
    )


def get_numstat(repo: str, base_ref: str) -> list[FileStat]:
    """Return per-file addition/deletion counts for `base_ref...HEAD`."""
    rc, out, err = run_git(
        repo, ["diff", "--numstat", "-z", "--no-renames", f"{base_ref}...HEAD"]
    )
    if rc != 0:
        raise GitError(f"git diff --numstat failed for {base_ref}...HEAD: {err.strip()}")

    stats: list[FileStat] = []
    for record in out.split("\x00"):
        if not record:
            continue
        parts = record.split("\t", 2)
        if len(parts) != 3:
            continue
        added_s, deleted_s, path = parts
        if added_s == "-" or deleted_s == "-":
            stats.append(FileStat(path=path, added=None, deleted=None, is_binary=True))
        else:
            stats.append(
                FileStat(
                    path=path,
                    added=int(added_s),
                    deleted=int(deleted_s),
                    is_binary=False,
                )
            )
    return stats


def get_unified_diff(repo: str, base_ref: str) -> str:
    """Return zero-context unified diff for `base_ref...HEAD`."""
    rc, out, err = run_git(
        repo,
        [
            "diff",
            "-U0",
            "--no-renames",
            "--no-color",
            "--no-ext-diff",
            f"{base_ref}...HEAD",
        ],
    )
    if rc != 0:
        raise GitError(f"git diff failed for {base_ref}...HEAD: {err.strip()}")
    return out


def get_commit_messages(repo: str, base_ref: str) -> list[CommitInfo]:
    """Return commit SHAs and full messages in `base_ref..HEAD`."""
    rc, out, err = run_git(
        repo, ["log", "--format=%H%x1f%B%x1e", f"{base_ref}..HEAD"]
    )
    if rc != 0:
        raise GitError(f"git log failed for {base_ref}..HEAD: {err.strip()}")
    commits: list[CommitInfo] = []
    for raw in out.split("\x1e"):
        chunk = raw.strip("\n")
        if not chunk or "\x1f" not in chunk:
            continue
        sha, msg = chunk.split("\x1f", 1)
        commits.append(CommitInfo(sha=sha.strip(), message=msg.strip()))
    return commits


def is_tracked_file(repo: str, file_path: str) -> bool:
    """Return True if `file_path` resolves inside `repo` and is tracked by git."""
    real_repo = os.path.realpath(repo)
    real_file = os.path.realpath(file_path)
    try:
        common = os.path.commonpath([real_repo, real_file])
    except ValueError:
        return False
    if common != real_repo or real_file == real_repo:
        return False
    rel = os.path.relpath(real_file, real_repo)
    rc, _, _ = run_git(repo, ["ls-files", "--error-unmatch", "--", rel])
    return rc == 0
