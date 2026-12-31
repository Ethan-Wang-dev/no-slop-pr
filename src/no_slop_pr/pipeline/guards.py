"""Deterministic pre-flight heterogeneity, protected-path, issue-policy, and repro-tamper guards (Layer 1)."""

from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import os
import re
import shlex
import shutil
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
    pat = _norm_rel(pattern.strip().lstrip("/")).lstrip("/").lower()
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


_MAX_DIR_LOCK_FILES = 200
_WALK_SKIP_DIRS = frozenset({
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".git", "node_modules", ".venv", "venv", ".tox", ".nox",
})
_WALK_SKIP_SUFFIXES = (".pyc", ".pyo")
_LINE_COL_SUFFIX_RE = re.compile(r"(?::\d+)+$")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_NAMES = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash"})
_SHELL_BUILTINS = frozenset({
    "false", "true", "test", "[", ":", "echo", "printf", "exit", "cd", "pwd",
    "export", "unset", "set", "eval", "exec", "command", "builtin", "source", ".",
    "pushd", "popd", "read", "shift", "return", "trap",
})
_INLINE_INTERPRETER_FLAGS: dict[str, frozenset[str]] = {
    "python": frozenset({"-c"}),
    "pypy": frozenset({"-c"}),
    "pwsh": frozenset({"-c", "-command"}),
    "node": frozenset({"-e", "--eval", "-p", "--print"}),
    "bun": frozenset({"-e", "--eval", "-p", "--print"}),
    "ruby": frozenset({"-e"}),
    "perl": frozenset({"-e", "-E"}),
    "php": frozenset({"-r"}),
    "lua": frozenset({"-e"}),
    "rscript": frozenset({"-e"}),
}
_SCRIPT_RUNNERS = frozenset({
    "python", "pypy", "bash", "sh", "zsh", "dash", "ksh", "ash",
    "node", "deno", "bun", "tsx", "ts-node", "ruby", "perl", "php", "lua", "pwsh", "rscript",
})
_SCRIPT_SUFFIXES = frozenset({
    ".py", ".sh", ".bash", ".zsh", ".ksh", ".rb", ".js", ".mjs", ".cjs",
    ".ts", ".mts", ".cts", ".pl", ".php", ".lua", ".ps1",
})
_SCRIPT_DIR_PARTS = frozenset({
    "scripts", "script", "tools", "tool", "hack", "bin", "repro", "repros", "ci", "dev",
})
_PATH_EXT_RE = re.compile(
    r"\.(?:py|rb|js|jsx|mjs|cjs|ts|tsx|mts|cts|go|rs|java|kt|kts|c|cc|cpp|cxx|h|hpp|cs|php|sh|bash|zsh|pl|swift|scala|ex|exs|lua|ps1)$",
    re.IGNORECASE,
)
_FLAG_TAKES_NON_PATH_ARG = frozenset({
    "-k", "-n", "-o", "-w", "-r", "-t", "-run", "-p", "-u", "-i", "-c", "-j", "-f",
    "--tb", "--maxfail", "--junitxml", "--junit-xml", "--html", "--log-file",
    "--basetemp", "--cov", "--cov-config", "--cov-report", "--rootdir",
    "--config", "--confcutdir", "--ignore", "--ignore-glob", "--deselect",
    "--grep", "--filter", "--testnamepattern", "--test-name-pattern",
    "--run", "--out", "--output", "--timeout", "--workers", "--jobs",
    "--format", "--tag",
})
_REDIR_OPS = frozenset({">", ">>", "<", "2>", "2>>", "1>", "1>>", "&>", "&>>", ">&", "<&"})
_SEG_SEPS = frozenset({"&&", "||", ";", "|", "&"})
_LAUNCHER_SINGLE = frozenset({"exec", "command", "nohup", "time", "npx", "sudo"})
_LAUNCHER_SUBCMD: dict[str, frozenset[str]] = {
    "bundle": frozenset({"exec"}),
    "uv": frozenset({"run"}),
    "poetry": frozenset({"run"}),
    "pipenv": frozenset({"run"}),
    "pnpm": frozenset({"exec"}),
    "yarn": frozenset({"exec"}),
}


@dataclass(frozen=True)
class ReproCommandInspection:
    locked_files: tuple[str, ...]
    missing_repo_paths: tuple[str, ...]
    is_inline: bool
    has_external_script: bool
    commands_executable: bool


def _is_lockable_repro_candidate(rel_path: str) -> bool:
    return classify_file(rel_path) == "test" or "repro" in os.path.basename(rel_path).lower()


def _is_repo_script_file(rel_path: str, real_file: str) -> bool:
    _, ext = os.path.splitext(rel_path)
    if ext.lower() in _SCRIPT_SUFFIXES:
        return True
    parts = set(rel_path.lower().split("/")[:-1])
    if parts & _SCRIPT_DIR_PARTS:
        return True
    return os.access(real_file, os.X_OK)


def _normalize_cmd_name(cmd: str) -> str:
    base = os.path.basename(cmd.replace("\\", "/")).lower()
    if base.endswith(".exe"):
        base = base[:-4]
    if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", base):
        return "python"
    if re.fullmatch(r"pypy\d*", base):
        return "pypy"
    return base


def _tokenize_shell_command(command: str) -> list[str]:
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        return list(lexer)
    except ValueError:
        return command.split()


def _collect_test_files_in_dir(real_wt: str, dir_path: str, limit: int = _MAX_DIR_LOCK_FILES) -> list[str]:
    collected: list[str] = []
    for root, dirnames, filenames in os.walk(dir_path, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _WALK_SKIP_DIRS)
        for fname in sorted(filenames):
            if fname.endswith(_WALK_SKIP_SUFFIXES):
                continue
            full = os.path.join(root, fname)
            real_f = os.path.realpath(full)
            if not is_inside_repo(real_wt, real_f) or real_f == real_wt or not os.path.isfile(real_f):
                continue
            rel = os.path.relpath(real_f, real_wt).replace("\\", "/")
            if _is_lockable_repro_candidate(rel):
                collected.append(rel)
                if len(collected) >= limit:
                    return collected
    return collected


def _strip_test_target_suffix(raw: str, cur_dir: str) -> str:
    cand = raw.split("::", 1)[0].strip()
    if not cand:
        return ""
    probe = cand if os.path.isabs(cand) else os.path.join(cur_dir, cand)
    if os.path.exists(probe):
        return cand
    stripped = _LINE_COL_SUFFIX_RE.sub("", cand).strip()
    return stripped or cand


def _looks_like_repo_path(cand: str, real_wt: str) -> bool:
    if not cand or "://" in cand or any(ch in cand for ch in ("*", "?", "[", "]", "$", "\n", "\r")) or any(c.isspace() for c in cand):
        return False
    if os.path.isabs(cand):
        return is_inside_repo(real_wt, os.path.realpath(cand))
    return "/" in cand or "\\" in cand or bool(_PATH_EXT_RE.search(cand))


def _is_cmd_executable(cmd: str, cur_dir: str) -> bool:
    if not cmd:
        return False
    if cmd in _SHELL_BUILTINS:
        return True
    if "/" in cmd or "\\" in cmd:
        full = cmd if os.path.isabs(cmd) else os.path.join(cur_dir, cmd)
        return os.path.isfile(full) and os.access(full, os.X_OK)
    return shutil.which(cmd) is not None


def _try_lock_dotted_module(cand: str, cur_dir: str, real_wt: str, locked: set[str]) -> bool:
    if "." not in cand or "/" in cand or "\\" in cand or cand.startswith("."):
        return False
    parts = [p for p in cand.split(".") if p]
    for k in range(len(parts), 0, -1):
        rel_guess = "/".join(parts[:k]) + ".py"
        guess_full = os.path.join(cur_dir, rel_guess)
        if os.path.isfile(guess_full):
            real_guess = os.path.realpath(guess_full)
            if is_inside_repo(real_wt, real_guess) and real_guess != real_wt:
                rel = os.path.relpath(real_guess, real_wt).replace("\\", "/")
                if _is_lockable_repro_candidate(rel):
                    locked.add(rel)
                    return True
            break
    return False


def inspect_repro_command(
    repro_cmd: str,
    worktree_path: str,
    extra_files: Sequence[str] = (),
) -> ReproCommandInspection:
    """Inspect an explicit `--repro-cmd` to extract lockable files, missing repo paths, and command form."""
    real_wt = os.path.realpath(worktree_path)
    locked: set[str] = set()
    missing_paths: set[str] = set()
    state = {"is_inline": False, "has_external_script": False, "saw_cmd": False, "all_exec": True}

    for raw in extra_files:
        rel = normalize_repo_rel_path(real_wt, raw)
        full = os.path.realpath(os.path.join(real_wt, rel))
        if not os.path.isfile(full):
            raise PipelineError(f"--repro-file does not exist in worktree: {raw!r}")
        locked.add(rel)

    def _inspect_tokens(tokens: list[str], start_dir: str, depth: int) -> None:
        if depth > 4:
            return
        cur_dir = start_dir
        dir_stack: list[str] = []
        seg: list[str] = []

        def _flush_segment() -> None:
            nonlocal cur_dir, seg
            if not seg:
                return
            items = seg
            seg = []

            # Strip leading redirections / `!` / env assignments and simple launcher prefixes
            idx = 0
            while idx < len(items):
                t = items[idx]
                if t == "!":
                    idx += 1
                    continue
                if t in _REDIR_OPS:
                    idx += 2
                    continue
                if _ENV_ASSIGN_RE.match(t):
                    idx += 1
                    continue
                break
            if idx >= len(items):
                return

            # Unwrap `env [flags] [VAR=VAL ...]`, `timeout <dur>`, `bundle exec`, `uv run`, etc.
            while idx < len(items):
                raw_cmd = items[idx]
                norm = _normalize_cmd_name(raw_cmd)
                if norm == "env":
                    idx += 1
                    while idx < len(items):
                        et = items[idx]
                        if et in ("-u", "-C", "-S"):
                            idx += 2
                        elif et.startswith("-") or _ENV_ASSIGN_RE.match(et):
                            idx += 1
                        else:
                            break
                    continue
                if norm == "timeout":
                    idx += 1
                    while idx < len(items) and items[idx].startswith("-"):
                        idx += 2 if items[idx] in ("-k", "-s", "--kill-after", "--signal") else 1
                    if idx < len(items):
                        idx += 1  # duration
                    continue
                if norm in _LAUNCHER_SINGLE and idx + 1 < len(items):
                    idx += 1
                    while idx < len(items) and items[idx].startswith("-"):
                        idx += 1
                    continue
                if norm in _LAUNCHER_SUBCMD and idx + 1 < len(items) and items[idx + 1] in _LAUNCHER_SUBCMD[norm]:
                    idx += 2
                    continue
                break
            if idx >= len(items):
                return

            cmd_tok = items[idx]
            cmd_norm = _normalize_cmd_name(cmd_tok)
            args = items[idx + 1 :]
            state["saw_cmd"] = True
            if not _is_cmd_executable(cmd_tok, cur_dir):
                state["all_exec"] = False

            # Track `cd <dir>` / `pushd <dir>` subdirectory prefix
            if cmd_norm in ("cd", "pushd"):
                target: str | None = None
                for a in args:
                    if a == "--":
                        continue
                    if a.startswith("-") and a != "-":
                        continue
                    target = a
                    break
                if target and target != "-" and not target.startswith(("$", "~")):
                    next_full = target if os.path.isabs(target) else os.path.join(cur_dir, target)
                    if os.path.isdir(next_full):
                        real_next = os.path.realpath(next_full)
                        if is_inside_repo(real_wt, real_next):
                            cur_dir = real_next
                    elif not os.path.isabs(target) or is_inside_repo(real_wt, os.path.realpath(next_full)):
                        missing_paths.add(target)
                return

            # Unwrap simple shell wrappers: `bash -lc '...'`, `sh -c '...'`, etc.
            if cmd_norm in _SHELL_NAMES:
                ai = 0
                while ai < len(args):
                    a = args[ai]
                    if a == "--":
                        break
                    if a in ("-o", "+o"):
                        ai += 2
                        continue
                    if a.startswith("-") and not a.startswith("--") and "c" in a[1:]:
                        if ai + 1 < len(args):
                            _inspect_tokens(_tokenize_shell_command(args[ai + 1]), cur_dir, depth + 1)
                        return
                    if a.startswith("-"):
                        ai += 1
                        continue
                    break

            # Direct script execution as command word (e.g. `./scripts/repro.sh` or `scripts/check_bug.py`)
            if "/" in cmd_tok or "\\" in cmd_tok:
                cmd_full = cmd_tok if os.path.isabs(cmd_tok) else os.path.join(cur_dir, cmd_tok)
                if os.path.isfile(cmd_full):
                    real_cmd = os.path.realpath(cmd_full)
                    if is_inside_repo(real_wt, real_cmd) and real_cmd != real_wt:
                        rel_cmd = os.path.relpath(real_cmd, real_wt).replace("\\", "/")
                        if _is_lockable_repro_candidate(rel_cmd) or _is_repo_script_file(rel_cmd, real_cmd):
                            locked.add(rel_cmd)
                    elif os.path.isabs(cmd_tok) and os.path.splitext(cmd_tok)[1].lower() in _SCRIPT_SUFFIXES:
                        state["has_external_script"] = True
                elif not os.path.isabs(cmd_tok) or is_inside_repo(real_wt, os.path.realpath(cmd_full)):
                    missing_paths.add(cmd_tok)

            inline_flags = _INLINE_INTERPRETER_FLAGS.get(cmd_norm, frozenset())
            is_script_runner = cmd_norm in _SCRIPT_RUNNERS
            seen_runner_script = False

            ai = 0
            while ai < len(args):
                tok = args[ai]
                ai += 1
                if not tok:
                    continue
                if tok in _REDIR_OPS:
                    ai += 1
                    continue
                tok_low = tok.lower()
                if inline_flags and (tok_low in inline_flags or any(tok_low.startswith(f"{fl}=") for fl in inline_flags)):
                    state["is_inline"] = True
                    if "=" not in tok and ai < len(args):
                        ai += 1
                    continue
                if tok == "-m":
                    seen_runner_script = True
                    if ai < len(args):
                        mod_arg = args[ai]
                        ai += 1
                        _try_lock_dotted_module(mod_arg, cur_dir, real_wt, locked)
                    continue
                if tok.startswith("-"):
                    if "=" in tok:
                        flag_name, flag_val = tok.split("=", 1)
                        if flag_name.lower() in _FLAG_TAKES_NON_PATH_ARG:
                            continue
                        cand = _strip_test_target_suffix(flag_val.strip(), cur_dir)
                        if cand and "://" not in cand:
                            full = cand if os.path.isabs(cand) else os.path.join(cur_dir, cand)
                            if os.path.isfile(full):
                                real_f = os.path.realpath(full)
                                if is_inside_repo(real_wt, real_f) and real_f != real_wt:
                                    rel = os.path.relpath(real_f, real_wt).replace("\\", "/")
                                    if _is_lockable_repro_candidate(rel):
                                        locked.add(rel)
                    elif tok_low in _FLAG_TAKES_NON_PATH_ARG:
                        ai += 1
                    continue

                if "://" in tok:
                    continue
                cand = _strip_test_target_suffix(tok.strip(), cur_dir)
                if not cand:
                    continue
                dir_cand = cand[:-4] if cand.endswith("/...") else cand
                direct_full = dir_cand if os.path.isabs(dir_cand) else os.path.join(cur_dir, dir_cand)

                if os.path.isfile(direct_full):
                    real_direct = os.path.realpath(direct_full)
                    if is_inside_repo(real_wt, real_direct) and real_direct != real_wt:
                        rel = os.path.relpath(real_direct, real_wt).replace("\\", "/")
                        in_script_dir = bool(set(rel.lower().split("/")[:-1]) & _SCRIPT_DIR_PARTS)
                        is_direct_script = (
                            (is_script_runner and not seen_runner_script and _is_repo_script_file(rel, real_direct))
                            or (in_script_dir and _is_repo_script_file(rel, real_direct))
                        )
                        if is_script_runner and not seen_runner_script:
                            seen_runner_script = True
                        if _is_lockable_repro_candidate(rel) or is_direct_script:
                            locked.add(rel)
                    elif os.path.isabs(dir_cand):
                        state["has_external_script"] = True
                    continue

                if os.path.isdir(direct_full):
                    real_dir = os.path.realpath(direct_full)
                    if is_inside_repo(real_wt, real_dir) and real_dir != real_wt:
                        locked.update(_collect_test_files_in_dir(real_wt, real_dir))
                    continue

                if _try_lock_dotted_module(cand, cur_dir, real_wt, locked):
                    continue

                if _looks_like_repo_path(cand, real_wt):
                    missing_paths.add(cand)

        for tok in tokens:
            if tok == "(":
                _flush_segment()
                dir_stack.append(cur_dir)
            elif tok == ")":
                _flush_segment()
                if dir_stack:
                    cur_dir = dir_stack.pop()
            elif tok in _SEG_SEPS:
                _flush_segment()
            else:
                seg.append(tok)
        _flush_segment()

    if repro_cmd.strip():
        _inspect_tokens(_tokenize_shell_command(repro_cmd), real_wt, 0)

    return ReproCommandInspection(
        locked_files=tuple(sorted(locked)),
        missing_repo_paths=tuple(sorted(missing_paths)),
        is_inline=state["is_inline"],
        has_external_script=state["has_external_script"],
        commands_executable=state["saw_cmd"] and state["all_exec"],
    )


def extract_repro_file_candidates(
    repro_cmd: str,
    worktree_path: str,
    extra_files: Sequence[str] = (),
) -> list[str]:
    """Deterministically extract existing repo files to SHA-256 lock for an explicit `--repro-cmd`."""
    return list(inspect_repro_command(repro_cmd, worktree_path, extra_files).locked_files)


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
