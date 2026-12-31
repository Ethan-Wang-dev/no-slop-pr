"""Safe git subprocess helpers (`-c core.quotePath=false`, `-M` rename aware)."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import subprocess
from typing import Sequence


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


GIT_ENV_STRIP: frozenset[str] = frozenset({
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_SUPER_PREFIX",
})


def run_git(repo: str, args: list[str], *, strip_git_env: bool = False) -> tuple[int, str, str]:
    """Run git in `repo` with unquoted paths and no shell."""
    env = (
        {k: v for k, v in os.environ.items() if k not in GIT_ENV_STRIP}
        if strip_git_env
        else None
    )
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotePath=false", "-C", repo, *args],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            env=env,
        )
    except FileNotFoundError as exc:
        raise GitError("git executable not found in PATH") from exc
    except OSError as exc:
        raise GitError(f"Failed to execute git in {repo}: {exc}") from exc
    return proc.returncode, proc.stdout, proc.stderr


def _git_ok(
    repo: str,
    args: list[str],
    err_prefix: str,
    *,
    require_nonempty: bool = True,
    strip_git_env: bool = False,
) -> str:
    rc, out, err = run_git(repo, args, strip_git_env=strip_git_env)
    if rc != 0 or (require_nonempty and not out.strip()):
        raise GitError(f"{err_prefix}: {err.strip()}")
    return out


def get_repo_root(path: str, *, strip_git_env: bool = False) -> str:
    if not os.path.exists(path):
        raise GitError(f"Repository path does not exist: {path}")
    target = path if os.path.isdir(path) else os.path.dirname(os.path.abspath(path))
    return os.path.realpath(
        _git_ok(
            target,
            ["rev-parse", "--show-toplevel"],
            f"Not a git repository: {path}",
            strip_git_env=strip_git_env,
        ).strip()
    )


def get_checkout_roots(repo: str) -> list[str]:
    """Return every worktree path of `repo` and its common git directory."""
    listing = _git_ok(
        repo,
        ["worktree", "list", "--porcelain"],
        "git worktree list failed",
        strip_git_env=True,
    )
    common = _git_ok(
        repo,
        ["rev-parse", "--git-common-dir"],
        "cannot locate git directory",
        strip_git_env=True,
    ).rstrip("\n")
    roots = [
        line.removeprefix("worktree ")
        for line in listing.splitlines()
        if line.startswith("worktree ")
    ]
    roots.append(common if os.path.isabs(common) else os.path.join(repo, common))
    return roots


def get_hook_path(repo: str, hook_name: str = "pre-push") -> str:
    raw = _git_ok(repo, ["rev-parse", "--git-path", f"hooks/{hook_name}"], "Unable to locate git hook path").strip()
    return raw if os.path.isabs(raw) else os.path.normpath(os.path.join(repo, raw))


def get_head_sha(repo: str) -> str:
    return _git_ok(repo, ["rev-parse", "--verify", "HEAD^{commit}"], "Unable to resolve HEAD commit").strip()


def get_current_branch(repo: str) -> str:
    return _git_ok(repo, ["rev-parse", "--abbrev-ref", "HEAD"], "Unable to resolve current branch").strip()


def get_symbolic_head(repo: str | os.PathLike[str]) -> str | None:
    """Return full symbolic ref of HEAD (e.g. 'refs/heads/main') or None if detached."""
    rc, out, _ = run_git(os.fspath(repo), ["symbolic-ref", "--quiet", "HEAD"])
    return out.strip() if rc == 0 and out.strip() else None


def validate_branch_name(repo: str | os.PathLike[str], branch_name: str) -> str:
    """Validate that `branch_name` is a legal git branch name, returning the stripped name."""
    cleaned = branch_name.strip()
    if not cleaned or cleaned.startswith("-"):
        raise GitError(f"Invalid branch name: {branch_name!r}")
    rc_fmt, _, err_fmt = run_git(os.fspath(repo), ["check-ref-format", "--branch", cleaned])
    if rc_fmt != 0:
        raise GitError(f"Invalid branch name {branch_name!r}: {err_fmt.strip()}")
    return cleaned


def branch_exists(repo: str | os.PathLike[str], branch_name: str) -> bool:
    """True when `refs/heads/<branch_name>` already exists in `repo`."""
    cleaned = branch_name.strip()
    if not cleaned or cleaned.startswith("-"):
        return False
    return run_git(os.fspath(repo), ["show-ref", "--verify", "--quiet", f"refs/heads/{cleaned}"])[0] == 0


def file_exists_at_ref(repo: str | os.PathLike[str], ref: str, rel_path: str) -> bool:
    """True when `rel_path` exists as a tracked object in git `ref`."""
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm or norm.startswith("/") or ".." in norm.split("/"):
        return False
    return run_git(os.fspath(repo), ["cat-file", "-e", f"{ref}:{norm}"])[0] == 0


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


def get_deleted_paths(repo: str, base_ref: str, head_ref: str = "HEAD") -> set[str]:
    """Return paths deleted (`--diff-filter=D`) in `base_ref...head_ref`."""
    out = _git_ok(
        repo,
        ["diff", "--name-only", "--diff-filter=D", "-z", "-M", f"{base_ref}...{head_ref}"],
        f"git diff --name-only failed for {base_ref}...{head_ref}",
        require_nonempty=False,
    )
    return {p for p in out.split("\x00") if p}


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


def resolve_commit_sha(
    repo: str | os.PathLike[str], ref: str, *, strip_git_env: bool = False
) -> str:
    """Resolve `ref` to its full commit SHA, raising `GitError` if invalid or missing."""
    cleaned = ref.strip()
    if not cleaned or cleaned.startswith("-"):
        raise GitError(f"Invalid git ref: {ref!r}")
    return _git_ok(
        os.fspath(repo),
        ["rev-parse", "--verify", "--quiet", f"{cleaned}^{{commit}}"],
        f"Unable to resolve commit ref {ref!r}",
        strip_git_env=strip_git_env,
    ).strip()


def create_worktree(
    repo: str | os.PathLike[str],
    worktree_path: str | os.PathLike[str],
    branch_name: str,
    base_ref: str,
) -> None:
    """Create an isolated git worktree strictly outside `repo` on a new branch off `base_ref`."""
    real_repo = get_repo_root(os.fspath(repo))
    wt_str = os.fspath(worktree_path)
    real_wt = os.path.realpath(wt_str)
    if is_inside_repo(real_repo, real_wt):
        raise GitError(f"Worktree path must be outside the repository root: {wt_str}")
    cleaned_branch = validate_branch_name(real_repo, branch_name)
    if os.path.lexists(real_wt):
        raise GitError(f"Worktree path already exists: {wt_str}")
    base_sha = resolve_commit_sha(real_repo, base_ref)
    parent = os.path.dirname(real_wt)
    if parent:
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError as exc:
            raise GitError(f"Unable to create parent directory for worktree {wt_str}: {exc}") from exc
    _git_ok(
        real_repo,
        ["worktree", "add", "-b", cleaned_branch, "--", real_wt, base_sha],
        f"Failed to create git worktree at {wt_str}",
        require_nonempty=False,
    )


def remove_worktree(
    repo: str | os.PathLike[str],
    worktree_path: str | os.PathLike[str],
    *,
    force: bool = False,
) -> None:
    """Remove an existing git worktree created for `repo`."""
    real_repo = get_repo_root(os.fspath(repo), strip_git_env=True)
    real_wt = os.path.realpath(os.fspath(worktree_path))
    args = ["worktree", "remove", *(["--force"] if force else []), "--", real_wt]
    _git_ok(
        real_repo,
        args,
        f"Failed to remove git worktree {worktree_path}",
        require_nonempty=False,
        strip_git_env=True,
    )


_WORKTREE_CACHE_DIR_PARTS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
_WORKTREE_CACHE_SUFFIXES = (".pyc", ".pyo")


def _is_cache_artifact_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return False
    return bool(set(norm.split("/")) & _WORKTREE_CACHE_DIR_PARTS) or norm.endswith(_WORKTREE_CACHE_SUFFIXES)


def _list_untracked_paths(worktree: str) -> list[str]:
    out_status = _git_ok(
        worktree,
        ["status", "--porcelain", "-z", "--untracked-files=all"],
        "Failed to inspect worktree status",
        require_nonempty=False,
    )
    untracked: list[str] = []
    tokens = iter(out_status.split("\x00"))
    for entry in tokens:
        if len(entry) < 4:
            continue
        if "R" in entry[:2] or "C" in entry[:2]:
            next(tokens, None)
            continue
        if entry[:2] == "??":
            rel = entry[3:].replace("\\", "/")
            if rel:
                untracked.append(rel)
    return untracked


def commit_all_in_worktree(
    worktree: str | os.PathLike[str],
    message: str,
    *,
    base_sha: str | None = None,
    expected_branch: str | None = None,
) -> str:
    """Stage all changes in `worktree` and create a clean commit (no AI trailers), returning HEAD SHA."""
    wt = os.fspath(worktree)
    msg = message.strip()
    if not msg:
        raise GitError("Commit message must be non-empty")
    if expected_branch is not None:
        sym = get_symbolic_head(wt)
        expected_ref = f"refs/heads/{expected_branch}"
        if sym != expected_ref:
            raise GitError(
                f"WORKTREE_BRANCH_CHANGED: expected HEAD attached to {expected_ref!r}, found {sym or 'detached HEAD'!r}"
            )
    if base_sha is not None:
        head_now = get_head_sha(wt)
        if head_now.lower() != base_sha.strip().lower():
            _git_ok(wt, ["reset", "--soft", base_sha.strip()], "Failed to reset worktree branch to base_sha", require_nonempty=False)
    untracked_cache = [p for p in _list_untracked_paths(wt) if _is_cache_artifact_path(p)]
    _git_ok(wt, ["add", "-A"], "Failed to stage changes in worktree", require_nonempty=False)
    if untracked_cache:
        run_git(wt, ["reset", "-q", "HEAD", "--", *[f":(literal){p}" for p in untracked_cache]])
    rc_diff, _, _ = run_git(wt, ["diff", "--cached", "--quiet"])
    if rc_diff == 0:
        raise GitError("No changes to commit in worktree")
    identity_args: list[str] = []
    if run_git(wt, ["config", "user.name"])[0] != 0:
        identity_args.extend(["-c", "user.name=no-slop-pr"])
    if run_git(wt, ["config", "user.email"])[0] != 0:
        identity_args.extend(["-c", "user.email=no-slop-pr@localhost"])
    _git_ok(
        wt,
        [*identity_args, "-c", "commit.gpgsign=false", "commit", "-m", msg],
        "Failed to commit changes in worktree",
        require_nonempty=False,
    )
    return get_head_sha(wt)


def hash_files(root: str | os.PathLike[str], rel_paths: Sequence[str]) -> dict[str, str]:
    """Return `{posix_rel_path: sha256_hex}` (or `'<missing>'` if absent) for files strictly inside `root`."""
    real_root = os.path.realpath(os.fspath(root))
    digests: dict[str, str] = {}
    for raw_rel in rel_paths:
        norm = raw_rel.replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        if not norm or norm.startswith("/") or ".." in norm.split("/"):
            raise GitError(f"Invalid relative path for hashing: {raw_rel!r}")
        full = os.path.join(real_root, norm)
        if not os.path.lexists(full):
            digests[norm] = "<missing>"
            continue
        real_full = os.path.realpath(full)
        if not is_inside_repo(real_root, real_full) or not os.path.isfile(real_full):
            digests[norm] = "<missing>"
            continue
        try:
            with open(real_full, "rb") as fh:
                digests[norm] = hashlib.sha256(fh.read()).hexdigest()
        except OSError:
            digests[norm] = "<missing>"
    return digests


def list_committed_changed_paths(
    worktree: str | os.PathLike[str],
    base_sha: str,
    head_ref: str = "HEAD",
) -> list[str]:
    """Return sorted POSIX paths changed between `base_sha` and `head_ref` with renames disabled."""
    wt = os.fspath(worktree)
    out_diff = _git_ok(
        wt,
        ["diff", "--no-renames", "--name-only", "-z", base_sha, head_ref],
        f"Failed to list committed diff between {base_sha} and {head_ref}",
        require_nonempty=False,
    )
    return sorted({tok.replace("\\", "/") for tok in out_diff.split("\x00") if tok})


def list_worktree_changed_paths(worktree: str | os.PathLike[str], base_sha: str) -> list[str]:
    """Return sorted repo-relative POSIX paths modified, added, deleted, or untracked relative to `base_sha`."""
    wt = os.fspath(worktree)
    paths: set[str] = set()
    out_diff = _git_ok(
        wt,
        ["diff", "--no-renames", "--name-only", "-z", base_sha],
        f"Failed to list worktree diff against {base_sha}",
        require_nonempty=False,
    )
    for tok in out_diff.split("\x00"):
        if tok:
            paths.add(tok.replace("\\", "/"))
    for rel in _list_untracked_paths(wt):
        paths.add(rel)
    return sorted(paths)


def get_commit_trailers(
    repo: str, base_ref: str, head_ref: str = "HEAD"
) -> list[tuple[str, list[tuple[str, str]]]]:
    """Return ``(sha, [(key, value), ...])`` per commit in ``base_ref..head_ref``.

    Only git's own parsed trailer block is reported, never look-alike body text.
    """
    out = _git_ok(
        repo,
        [
            "-c",
            "trailer.separators=:",
            "log",
            "-z",
            "--format=%H%n%(trailers:only=true,unfold=true)",
            f"{base_ref}..{head_ref}",
        ],
        f"git log trailers failed for {base_ref}..{head_ref}",
        require_nonempty=False,
    )
    commits: list[tuple[str, list[tuple[str, str]]]] = []
    for record in out.split("\x00"):
        sha, _, block = record.strip("\n").partition("\n")
        sha = sha.strip()
        if not sha:
            continue
        trailers: list[tuple[str, str]] = []
        for line in block.split("\n"):
            key, separator, value = line.partition(":")
            if separator and key.strip():
                trailers.append((key.strip(), value.strip()))
        commits.append((sha, trailers))
    return commits


def list_files_at_ref(repo: str, ref: str) -> list[str]:
    """Return the sorted POSIX paths of all files tracked at ``ref``."""
    out = _git_ok(
        repo,
        ["ls-tree", "-r", "-z", "--name-only", ref],
        f"git ls-tree failed for {ref}",
        require_nonempty=False,
    )
    return sorted(path for path in out.split("\x00") if path)


def get_merge_base(repo: str | os.PathLike[str], base_ref: str, head_ref: str) -> str:
    """Return the merge-base commit SHA of two refs."""
    for label, ref in (("base", base_ref), ("head", head_ref)):
        if not ref.strip() or ref.startswith("-"):
            raise GitError(f"invalid {label} ref: {ref!r}")
    code, out, stderr = run_git(os.fspath(repo), ["merge-base", base_ref, head_ref])
    sha = out.strip()
    if code != 0 or not sha:
        detail = stderr.strip() or "no common ancestor found"
        raise GitError(
            f"cannot find merge base of {base_ref} and {head_ref}: {detail} "
            "(if this is a shallow clone, fetch more history or pass --unshallow to git fetch)"
        )
    return sha


def create_detached_worktree(
    repo: str | os.PathLike[str], path: str | os.PathLike[str], sha: str
) -> Path:
    """Create a detached worktree at a new path outside the repository."""
    real_repo = get_repo_root(os.fspath(repo), strip_git_env=True)
    real_wt = os.path.realpath(path)
    if os.path.lexists(path) or os.path.lexists(real_wt):
        raise GitError(f"refusing to overwrite existing path: {os.fspath(path)}")
    if is_inside_repo(real_repo, real_wt):
        raise GitError(f"worktree path must be outside repository: {os.fspath(path)}")
    commit_sha = resolve_commit_sha(real_repo, sha, strip_git_env=True)
    os.makedirs(os.path.dirname(real_wt), exist_ok=True)
    _git_ok(
        real_repo,
        [
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "--detach",
            "--",
            real_wt,
            commit_sha,
        ],
        "git worktree add failed",
        require_nonempty=False,
        strip_git_env=True,
    )
    return Path(real_wt)
