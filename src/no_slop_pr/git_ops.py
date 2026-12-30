"""Safe git subprocess helpers (`-c core.quotePath=false`, `-M` rename aware)."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
import subprocess


class GitError(RuntimeError):
    """Raised when a required git inspection command fails."""


@dataclass(frozen=True)
class FileStat:
    path: str
    old_path: str | None
    added: int | None
    deleted: int | None
    is_binary: bool

    @property
    def is_pure_rename(self) -> bool:
        return self.old_path is not None and not self.is_binary and self.added == 0 and self.deleted == 0


def run_git(repo: str, args: list[str]) -> tuple[int, str, str]:
    """Run git in `repo` with unquoted paths and no shell."""
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotePath=false", "-C", repo, *args],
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


def _git_ok(repo: str, args: list[str], err_prefix: str, *, require_nonempty: bool = True) -> str:
    rc, out, err = run_git(repo, args)
    if rc != 0 or (require_nonempty and not out.strip()):
        raise GitError(f"{err_prefix}: {err.strip()}")
    return out


def get_repo_root(path: str) -> str:
    if not os.path.exists(path):
        raise GitError(f"Repository path does not exist: {path}")
    target = path if os.path.isdir(path) else os.path.dirname(os.path.abspath(path))
    return os.path.realpath(_git_ok(target, ["rev-parse", "--show-toplevel"], f"Not a git repository: {path}").strip())


def get_hook_path(repo: str, hook_name: str = "pre-push") -> str:
    raw = _git_ok(repo, ["rev-parse", "--git-path", f"hooks/{hook_name}"], "Unable to locate git hook path").strip()
    return raw if os.path.isabs(raw) else os.path.normpath(os.path.join(repo, raw))


def get_head_sha(repo: str) -> str:
    return _git_ok(repo, ["rev-parse", "--verify", "HEAD^{commit}"], "Unable to resolve HEAD commit").strip()


def get_current_branch(repo: str) -> str:
    return _git_ok(repo, ["rev-parse", "--abbrev-ref", "HEAD"], "Unable to resolve current branch").strip()


def get_dirty_tracked_files(repo: str) -> list[str]:
    out = _git_ok(repo, ["status", "--porcelain", "--untracked-files=no"], "Unable to inspect git status", require_nonempty=False)
    return [line[3:].strip() for line in out.splitlines() if len(line) >= 4]


def _ref_exists(repo: str, ref: str) -> bool:
    if not ref or ref.startswith("-"):
        return False
    return run_git(repo, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"])[0] == 0


def resolve_head_ref(repo: str, head_ref: str | None = None) -> tuple[str, str]:
    """Resolve target head ref (default `HEAD`) to `(commit_sha, branch_or_ref)`."""
    if head_ref is None:
        return get_head_sha(repo), get_current_branch(repo)
    cleaned = head_ref.strip()
    if not cleaned or cleaned.startswith("-"):
        raise GitError(f"Head ref not found: {head_ref!r}")
    rc, out, _ = run_git(repo, ["rev-parse", "--verify", "--quiet", f"{cleaned}^{{commit}}"])
    if rc != 0 or not out.strip():
        raise GitError(f"Head ref not found: {head_ref!r}")
    sha = out.strip()
    if cleaned == "HEAD":
        return sha, get_current_branch(repo)
    rc_b, out_b, _ = run_git(repo, ["rev-parse", "--abbrev-ref", cleaned])
    label = out_b.strip() if rc_b == 0 and out_b.strip() else cleaned
    return sha, label


def detect_base_ref(repo: str, explicit_base: str | None = None) -> str:
    if explicit_base:
        if not _ref_exists(repo, explicit_base):
            raise GitError(f"Base ref not found: {explicit_base!r}")
        return explicit_base

    rc, sym_out, _ = run_git(repo, ["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"])
    candidates = ([sym_out.strip()] if rc == 0 and sym_out.strip() else []) + [
        "origin/main",
        "origin/master",
        "main",
        "master",
    ]
    for candidate in dict.fromkeys(candidates):
        if _ref_exists(repo, candidate):
            return candidate
    raise GitError("Unable to auto-detect base ref; pass --base <ref>")


def get_numstat(repo: str, base_ref: str, head_ref: str = "HEAD") -> list[FileStat]:
    """Return rename-aware per-file diff stats for `base_ref...head_ref`."""
    out = _git_ok(
        repo,
        ["diff", "--numstat", "-z", "-M", f"{base_ref}...{head_ref}"],
        f"git diff --numstat failed for {base_ref}...{head_ref}",
        require_nonempty=False,
    )
    tokens, stats, i = out.split("\x00"), [], 0
    while i < len(tokens):
        rec = tokens[i]
        i += 1
        if not rec or "\t" not in rec:
            continue
        parts = rec.split("\t", 2)
        if len(parts) != 3:
            continue
        added_s, deleted_s, path = parts
        old_path: str | None = None
        if path == "" and i + 1 < len(tokens):  # `-z -M` rename: `<add>\t<del>\t\0<old>\0<new>\0`
            old_path, path = tokens[i], tokens[i + 1]
            i += 2
        is_bin = added_s == "-" or deleted_s == "-"
        stats.append(FileStat(path, old_path, None if is_bin else int(added_s), None if is_bin else int(deleted_s), is_bin))
    return stats


def get_unified_diff(repo: str, base_ref: str, head_ref: str = "HEAD") -> str:
    return _git_ok(
        repo,
        ["diff", "-U0", "-M", "--no-color", "--no-ext-diff", f"{base_ref}...{head_ref}"],
        f"git diff failed for {base_ref}...{head_ref}",
        require_nonempty=False,
    )


def get_commit_messages(repo: str, base_ref: str, head_ref: str = "HEAD") -> list[tuple[str, str]]:
    out = _git_ok(
        repo,
        ["log", "--format=%H%x1f%B%x1e", f"{base_ref}..{head_ref}"],
        f"git log failed for {base_ref}..{head_ref}",
        require_nonempty=False,
    )
    commits: list[tuple[str, str]] = []
    for raw in out.split("\x1e"):
        chunk = raw.strip("\n")
        if chunk and "\x1f" in chunk:
            sha, msg = chunk.split("\x1f", 1)
            commits.append((sha.strip(), msg.strip()))
    return commits


def read_file_at_ref(repo: str, ref: str, rel_path: str) -> str | None:
    rc, out, _ = run_git(repo, ["show", f"{ref}:{rel_path}"])
    return out if rc == 0 else None


def is_tracked_file(repo: str, file_path: str) -> bool:
    real_repo, real_file = os.path.realpath(repo), os.path.realpath(file_path)
    try:
        if os.path.commonpath([real_repo, real_file]) != real_repo or real_file == real_repo:
            return False
    except ValueError:
        return False
    return run_git(repo, ["ls-files", "--error-unmatch", "--", os.path.relpath(real_file, real_repo)])[0] == 0


def is_inside_repo(repo_root: str, path: str) -> bool:
    try:
        return os.path.commonpath([repo_root, path]) == repo_root
    except ValueError:
        return False


def worktree_snapshot(repo_root: str) -> dict[str, str]:
    """Map each `git status` entry (tracked changes + untracked files) to a hash of the file's current bytes."""
    rc, out, err = run_git(repo_root, ["status", "--porcelain", "-z", "--untracked-files=all"])
    if rc != 0:
        raise GitError(f"Unable to inspect git status: {err.strip()}")
    snap: dict[str, str] = {}
    tokens = iter(out.split("\x00"))
    for entry in tokens:
        if len(entry) < 4:
            continue
        if "R" in entry[:2] or "C" in entry[:2]:
            next(tokens, None)  # `-z` rename/copy: the old path follows as its own token
        try:
            with open(os.path.join(repo_root, entry[3:]), "rb") as fh:
                snap[entry] = hashlib.sha256(fh.read()).hexdigest()
        except OSError:
            snap[entry] = ""
    return snap


def diff_worktree_snapshots(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Return sorted `git status` entries that changed, appeared, or disappeared between snapshots."""
    return sorted({k for k in after if before.get(k) != after[k]} | (before.keys() - after.keys()))
