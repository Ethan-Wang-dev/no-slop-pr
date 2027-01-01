"""Deterministic pre-flight heterogeneity, protected-path, issue-policy, and repro-tamper guards (Layer 1)."""

from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import json
import math
import os
import re
import shlex
import shutil
from typing import Any, Sequence

from no_slop_pr.checks import classify_file
from no_slop_pr.config import DEFAULT_PROTECTED_PATHS, VALID_ISSUE_POLICIES, VALID_REVIEW_LANES, VALID_TIERS
from no_slop_pr.git_ops import hash_files, is_inside_repo
from no_slop_pr.models import PipelineError, TaskBrief
from no_slop_pr.verify import (
    extract_model_family,
    is_placeholder_model,
    normalize_model_id,
    reject_duplicate_json_keys,
)

UNTRUSTED_SENSITIVE_PREFIXES: tuple[str, ...] = tuple(p for p in DEFAULT_PROTECTED_PATHS if p.endswith("/"))
UNTRUSTED_SENSITIVE_FILES: frozenset[str] = frozenset(p.lower() for p in DEFAULT_PROTECTED_PATHS if not p.endswith("/"))

VALID_ANGLE_B_VERDICTS = ("APPROVE", "FIX_FIRST", "DROP")
ANGLE_B_MIN_SCORE_L2 = 90
ANGLE_B_MIN_SCORE_L1 = 85
ANGLE_B_SCORE_MAXES: dict[str, int] = {
    "signal": 20,
    "scope_correctness": 20,
    "verification": 25,
    "risk_honesty": 15,
    "readability": 20,
}
ANGLE_B_CALIBRATED_MIN_SCORE_L1 = 82  # of 90
ANGLE_B_CALIBRATED_MIN_SCORE_L2 = 86  # of 90
ANGLE_B_MIN_CALIBRATED_REASON_CHARS = 15
ANGLE_B_VALID_EFFECTIVE_MAXES = (100, 90, 80, 70)
HIGH_RISK_PATH_KEYWORDS: tuple[str, ...] = (
    "auth",
    "security",
    "permission",
    "crypto",
    "token",
    "session",
    "migration",
    "state",
    "lock",
    "concurrency",
    "scheduler",
    "workflow",
)
_HEX_SHA_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
_CAMEL_SPLIT_RE = re.compile(r"([a-z0-9])([A-Z])")
_PATH_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")


def check_heterogeneity(
    coder_model: str | None,
    reviewer_model: str | None,
    *,
    allow_same_model: bool = False,
    coder_label: str = "--coder-model",
    reviewer_label: str = "--reviewer-model",
) -> str | None:
    """Return an error string if coder/reviewer models fail heterogeneity requirements, else `None`."""
    for label, value in ((coder_label, coder_model), (reviewer_label, reviewer_model)):
        if value is not None and (value.startswith("-") or any(c.isspace() for c in value)):
            return f"Invalid {label} {value!r}: expected a model id without whitespace or a leading '-'"

    if allow_same_model:
        return None

    if not coder_model or is_placeholder_model(coder_model):
        return (
            f"{coder_label} is required and must be a real model id "
            "(pass --allow-same-model only for local debugging)"
        )
    if not reviewer_model or is_placeholder_model(reviewer_model):
        return (
            f"{reviewer_label} is required and must be a real model id "
            "(pass --allow-same-model only for local debugging)"
        )
    if normalize_model_id(coder_model) == normalize_model_id(reviewer_model):
        return (
            f"{reviewer_label} ({reviewer_model!r}) must be distinct from {coder_label} ({coder_model!r}); "
            "pass --allow-same-model only for local debugging"
        )
    coder_fam = extract_model_family(coder_model)
    reviewer_fam = extract_model_family(reviewer_model)
    if coder_fam and coder_fam == reviewer_fam:
        return (
            f"{reviewer_label} ({reviewer_model!r}) shares model family {coder_fam!r} with "
            f"{coder_label} ({coder_model!r}); choose a different-family reviewer or pass --allow-same-model for local debugging"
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


def _matched_high_risk_keyword(path: str) -> str | None:
    """Return the first high-risk security/state-machine keyword matched by `path`, else `None`."""
    norm = _norm_rel(path)
    expanded = _CAMEL_SPLIT_RE.sub(r"\1_\2", norm).lower()
    tokens = [tok for tok in _PATH_TOKEN_SPLIT_RE.split(expanded) if tok]
    for tok in tokens:
        if tok in ("auth", "authn", "authz", "oauth", "oauth2", "reauth", "unauth") or tok.startswith(
            ("authenticat", "authoriz")
        ):
            return "auth"
        if tok.startswith("security"):
            return "security"
        if tok.startswith("permission"):
            return "permission"
        if tok.startswith("crypto"):
            return "crypto"
        if tok.startswith("token"):
            return "token"
        if tok.startswith("session"):
            return "session"
        if tok.startswith("migration"):
            return "migration"
        if tok in ("state", "states", "stateful", "statemachine"):
            return "state"
        if tok in ("lock", "locks", "locking", "deadlock", "filelock", "rwlock", "spinlock"):
            return "lock"
        if tok in ("concurrency", "concurrent"):
            return "concurrency"
        if tok.startswith("scheduler"):
            return "scheduler"
        if tok.startswith("workflow"):
            return "workflow"
    return None


def resolve_review_lane(
    configured_lane: str,
    *,
    prod_net: int,
    prod_added: int,
    prod_files: Sequence[str],
    triage_tier: str | None,
) -> tuple[str, str, str]:
    """Deterministically resolve `(effective_lane, effective_tier, reason)` for Phase 4f review routing."""
    if configured_lane not in VALID_REVIEW_LANES:
        raise ValueError(
            f"Unknown review_lane {configured_lane!r}; expected one of {', '.join(VALID_REVIEW_LANES)}"
        )

    l2_reasons: list[str] = []
    if prod_net > 35 or prod_added > 65:
        l2_reasons.append(f"diff size (prod_net={prod_net}, prod_added={prod_added})")
    if triage_tier == "L2":
        l2_reasons.append("triage tier L2")
    if len(prod_files) >= 3:
        l2_reasons.append(f"multi-file prod diff ({len(prod_files)} files)")
    risk_hits: list[str] = []
    for path in prod_files:
        kw = _matched_high_risk_keyword(path)
        if kw is not None:
            risk_hits.append(f"{path} ({kw})")
    if risk_hits:
        l2_reasons.append(f"high-risk path(s): {', '.join(risk_hits[:3])}")

    effective_tier = "L2" if l2_reasons else "L1"
    if configured_lane == "fast":
        return ("fast", effective_tier, "forced fast")
    if configured_lane == "dual":
        return ("dual", effective_tier, "forced dual")
    if effective_tier == "L2":
        return ("dual", "L2", f"auto L2: {'; '.join(l2_reasons)}")
    return ("fast", "L1", "auto L1: localized diff")


@dataclass(frozen=True)
class AngleBVerificationResult:
    passed: bool
    dropped: bool
    verdict: str | None
    score_total: int | None
    min_score: int
    reviewer_model: str | None
    vetoes: tuple[str, ...]
    blocking_issues: tuple[str, ...]
    subtraction_suggestions: tuple[str, ...]
    summary: str
    errors: tuple[str, ...]
    effective_max: int = 100
    nits: tuple[str, ...] = ()
    scores: dict[str, int | None] | None = None
    calibrated_reason: str | None = None


@dataclass(frozen=True)
class AngleBScoreEvaluation:
    scores: dict[str, int | None] | None
    score_total: int | None
    effective_max: int
    min_score: int
    calibrated_reason: str | None
    errors: tuple[str, ...]


def compute_angle_b_min_score(effective_tier: str, effective_max: int) -> int:
    """Return the pass bar on the `effective_max` scale (any tier other than L1 uses the stricter L2 bar)."""
    if effective_max not in ANGLE_B_VALID_EFFECTIVE_MAXES:
        raise ValueError(f"effective_max must be one of {ANGLE_B_VALID_EFFECTIVE_MAXES}, got {effective_max!r}")
    is_l1 = effective_tier == "L1"
    full_bar = ANGLE_B_MIN_SCORE_L1 if is_l1 else ANGLE_B_MIN_SCORE_L2
    calibrated_bar = ANGLE_B_CALIBRATED_MIN_SCORE_L1 if is_l1 else ANGLE_B_CALIBRATED_MIN_SCORE_L2
    if effective_max == 100:
        return full_bar
    if effective_max == 90:
        return calibrated_bar
    if effective_max == 80:
        return math.ceil(80 * full_bar / 100)
    return math.ceil(70 * calibrated_bar / 90)


def evaluate_angle_b_scores(
    scores_raw: Any,
    *,
    effective_max_raw: Any = None,
    calibrated_reason_raw: Any = None,
    effective_tier: str = "L2",
) -> AngleBScoreEvaluation:
    """Validate Angle B sub-scores and compute the total, scale, and pass bar deterministically."""
    errors: list[str] = []
    calibrated_reason: str | None = None
    if isinstance(calibrated_reason_raw, str):
        calibrated_reason = calibrated_reason_raw.strip() or None
    elif calibrated_reason_raw is not None:
        errors.append(
            f"[ANGLE_B_INVALID_FIELD] calibrated_reason must be a string when present, got {calibrated_reason_raw!r}"
        )

    clean_scores: dict[str, int | None] = {}
    if not isinstance(scores_raw, dict) or set(scores_raw) != set(ANGLE_B_SCORE_MAXES):
        got = sorted(map(str, scores_raw)) if isinstance(scores_raw, dict) else scores_raw
        errors.append(
            f"[ANGLE_B_INVALID_SCORE] scores must be an object with exactly the keys {tuple(ANGLE_B_SCORE_MAXES)}, got {got!r}"
        )
    else:
        for key, upper in ANGLE_B_SCORE_MAXES.items():
            value = scores_raw[key]
            nullable = key == "readability"
            if (nullable and value is None) or (
                isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= upper
            ):
                clean_scores[key] = value
            else:
                errors.append(
                    f"[ANGLE_B_INVALID_SCORE] scores.{key} must be an integer 0..{upper}{' or null' if nullable else ''}, got {value!r}"
                )
    if len(clean_scores) != len(ANGLE_B_SCORE_MAXES):
        return AngleBScoreEvaluation(
            scores=None,
            score_total=None,
            effective_max=100,
            min_score=compute_angle_b_min_score(effective_tier, 100),
            calibrated_reason=calibrated_reason,
            errors=tuple(errors),
        )

    base_max = 80 if clean_scores["readability"] is None else 100
    effective_max = base_max
    if effective_max_raw is not None:
        if (
            isinstance(effective_max_raw, bool)
            or not isinstance(effective_max_raw, int)
            or effective_max_raw not in (base_max, base_max - 10)
        ):
            errors.append(
                f"[ANGLE_B_INVALID_EFFECTIVE_MAX] effective_max must be {base_max} or {base_max - 10}, got {effective_max_raw!r}"
            )
        else:
            effective_max = effective_max_raw

    if effective_max == base_max - 10:
        if calibrated_reason is None or len(calibrated_reason) < ANGLE_B_MIN_CALIBRATED_REASON_CHARS:
            errors.append(
                f"[ANGLE_B_MISSING_CALIBRATED_REASON] effective_max {effective_max} requires calibrated_reason of at least {ANGLE_B_MIN_CALIBRATED_REASON_CHARS} characters"
            )
        # Calibration means no live run, so its 10 verification points cannot be claimed.
        verification_cap = ANGLE_B_SCORE_MAXES["verification"] - 10
        if (clean_scores["verification"] or 0) > verification_cap:
            errors.append(
                f"[ANGLE_B_CALIBRATION_INFLATION] effective_max {effective_max} requires verification <= {verification_cap}, got {clean_scores['verification']}"
            )

    return AngleBScoreEvaluation(
        scores=clean_scores,
        score_total=sum(v for v in clean_scores.values() if v is not None),
        effective_max=effective_max,
        min_score=compute_angle_b_min_score(effective_tier, effective_max),
        calibrated_reason=calibrated_reason,
        errors=tuple(errors),
    )


def _clean_str_list_field(raw: dict[str, Any], key: str, errors: list[str]) -> tuple[str, ...]:
    if key not in raw:
        errors.append(f"[ANGLE_B_MISSING_FIELD] Missing required Angle B field {key!r}")
        return ()
    val = raw[key]
    if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
        errors.append(f"[ANGLE_B_INVALID_FIELD] Angle B field {key!r} must be a list of strings")
        return ()
    return tuple(item.strip() for item in val if item.strip())


def verify_angle_b_receipt(
    receipt_path: str,
    *,
    live_head: str,
    author_model: str | None = None,
    effective_tier: str = "L2",
    allow_same_model: bool = False,
    expected_base_refs: Sequence[str] = (),
) -> AngleBVerificationResult:
    """Deterministically verify an Angle B strict-maintainer receipt with hard contradiction guards."""
    if effective_tier not in VALID_TIERS:
        effective_tier = "L2"
    min_score = ANGLE_B_MIN_SCORE_L1 if effective_tier == "L1" else ANGLE_B_MIN_SCORE_L2
    errors: list[str] = []

    if not receipt_path or not os.path.isfile(receipt_path):
        return AngleBVerificationResult(
            passed=False,
            dropped=False,
            verdict=None,
            score_total=None,
            min_score=min_score,
            reviewer_model=None,
            vetoes=(),
            blocking_issues=(),
            subtraction_suggestions=(),
            summary="",
            errors=(f"[ANGLE_B_RECEIPT_MISSING] Angle B receipt file not found: {receipt_path}",),
        )

    try:
        with open(receipt_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh, object_pairs_hook=reject_duplicate_json_keys)
    except (OSError, ValueError) as exc:
        return AngleBVerificationResult(
            passed=False,
            dropped=False,
            verdict=None,
            score_total=None,
            min_score=min_score,
            reviewer_model=None,
            vetoes=(),
            blocking_issues=(),
            subtraction_suggestions=(),
            summary="",
            errors=(f"[ANGLE_B_RECEIPT_JSON_ERROR] Failed to parse Angle B receipt JSON: {exc}",),
        )

    if not isinstance(raw, dict):
        return AngleBVerificationResult(
            passed=False,
            dropped=False,
            verdict=None,
            score_total=None,
            min_score=min_score,
            reviewer_model=None,
            vetoes=(),
            blocking_issues=(),
            subtraction_suggestions=(),
            summary="",
            errors=("[ANGLE_B_RECEIPT_SCHEMA_ERROR] Angle B receipt JSON root must be an object",),
        )

    # Elevate the bar to L2 if the receipt itself recorded L2 or feature so threshold cannot be downgraded
    if raw.get("effective_tier") in ("L2", "feature"):
        effective_tier = "L2"

    head_ok = False
    rec_head = raw.get("head_sha")
    if not isinstance(rec_head, str) or not _HEX_SHA_RE.match(rec_head.strip()):
        errors.append(
            f"[ANGLE_B_INVALID_HEAD_SHA] head_sha must be a 40-char SHA-1 or 64-char SHA-256 hex string, got {rec_head!r}"
        )
    elif rec_head.strip().lower() != live_head.strip().lower():
        errors.append(
            f"[ANGLE_B_HEAD_SHA_MISMATCH] Angle B receipt head_sha ({rec_head.strip()[:12]}) != live HEAD ({live_head.strip()[:12]})"
        )
    else:
        head_ok = True

    rec_base = raw.get("base_ref")
    if expected_base_refs and isinstance(rec_base, str) and rec_base.strip():
        if rec_base.strip() not in expected_base_refs:
            errors.append(
                f"[ANGLE_B_BASE_REF_MISMATCH] Angle B receipt base_ref ({rec_base!r}) does not match expected base"
            )

    verdict_raw = raw.get("verdict")
    verdict: str | None = verdict_raw if isinstance(verdict_raw, str) else None
    if verdict not in VALID_ANGLE_B_VERDICTS:
        errors.append(
            f"[ANGLE_B_INVALID_VERDICT] verdict must be one of {VALID_ANGLE_B_VERDICTS}, got {verdict_raw!r}"
        )

    # Never trust a recorded score_total: always recompute it from the sub-scores.
    evaluation = evaluate_angle_b_scores(
        raw.get("scores"),
        effective_max_raw=raw.get("effective_max"),
        calibrated_reason_raw=raw.get("calibrated_reason"),
        effective_tier=effective_tier,
    )
    errors.extend(evaluation.errors)
    score_total = evaluation.score_total
    min_score = evaluation.min_score

    vetoes = _clean_str_list_field(raw, "vetoes", errors)
    blocking_issues = _clean_str_list_field(raw, "blocking_issues", errors)
    subtraction_suggestions = _clean_str_list_field(raw, "subtraction_suggestions", errors)
    # Nit content is advisory and never blocks; only a malformed field is an error.
    nits = _clean_str_list_field(raw, "nits", errors) if "nits" in raw else ()

    summary_raw = raw.get("summary")
    summary = summary_raw.strip() if isinstance(summary_raw, str) else ""
    if not isinstance(summary_raw, str):
        errors.append("[ANGLE_B_INVALID_FIELD] Angle B field 'summary' must be a string")

    rec_reviewer = raw.get("reviewer_model")
    reviewer_model = rec_reviewer.strip() if isinstance(rec_reviewer, str) and rec_reviewer.strip() else None
    if reviewer_model is None:
        errors.append("[ANGLE_B_INVALID_REVIEWER_MODEL] reviewer_model must be a non-empty string")

    rec_author = raw.get("author_model")
    effective_author = (
        author_model.strip()
        if isinstance(author_model, str) and author_model.strip()
        else (rec_author.strip() if isinstance(rec_author, str) and rec_author.strip() else None)
    )
    if (
        isinstance(author_model, str)
        and author_model.strip()
        and isinstance(rec_author, str)
        and rec_author.strip()
        and not (allow_same_model and is_placeholder_model(rec_author) and is_placeholder_model(author_model))
        and normalize_model_id(author_model) != normalize_model_id(rec_author)
    ):
        errors.append(
            f"[ANGLE_B_AUTHOR_MODEL_MISMATCH] receipt author_model ({rec_author!r}) != expected author_model ({author_model!r})"
        )

    if not allow_same_model:
        reviewer_real = reviewer_model is not None and not is_placeholder_model(reviewer_model)
        author_real = effective_author is not None and not is_placeholder_model(effective_author)
        if reviewer_model is not None and is_placeholder_model(reviewer_model):
            errors.append(
                f"[ANGLE_B_MISSING_REVIEWER_MODEL] reviewer_model {reviewer_model!r} is a placeholder"
            )
        if not author_real:
            errors.append(
                f"[ANGLE_B_MISSING_AUTHOR_MODEL] author_model {effective_author!r} is missing or a placeholder"
            )
        if reviewer_real and author_real and reviewer_model is not None and effective_author is not None:
            if normalize_model_id(effective_author) == normalize_model_id(reviewer_model):
                errors.append(
                    f"[ANGLE_B_SAME_REVIEWER_MODEL] reviewer_model ({reviewer_model!r}) matches author_model ({effective_author!r})"
                )
            elif (fam_a := extract_model_family(effective_author)) and fam_a == extract_model_family(reviewer_model):
                errors.append(
                    f"[ANGLE_B_SAME_REVIEWER_MODEL_FAMILY] reviewer_model ({reviewer_model!r}) shares family {fam_a!r} with author_model ({effective_author!r})"
                )

    dropped = head_ok and verdict == "DROP"
    if verdict == "DROP":
        errors.append(f"[ANGLE_B_DROP] Angle B verdict is DROP: {summary or 'premise rejected'}")
    elif verdict == "FIX_FIRST":
        errors.append(f"[ANGLE_B_FIX_FIRST] Angle B verdict is FIX_FIRST: {summary or 'blocking issues reported'}")

    # Hard contradiction guards: reject even if model claimed APPROVE
    if vetoes:
        errors.append(f"[ANGLE_B_VETO] Angle B hard veto(es) triggered: {'; '.join(vetoes)}")
    if blocking_issues:
        errors.append(f"[ANGLE_B_BLOCKING_ISSUES] Angle B reported blocking issue(s): {'; '.join(blocking_issues)}")
    if score_total is not None and score_total < min_score:
        errors.append(
            f"[ANGLE_B_SCORE_BELOW_THRESHOLD] Angle B score {score_total}/{evaluation.effective_max} is below required minimum {min_score}/{evaluation.effective_max} for {effective_tier}"
        )

    passed = verdict == "APPROVE" and not dropped and not errors
    return AngleBVerificationResult(
        passed=passed,
        dropped=dropped,
        verdict=verdict,
        score_total=score_total,
        min_score=min_score,
        reviewer_model=reviewer_model,
        vetoes=vetoes,
        blocking_issues=blocking_issues,
        subtraction_suggestions=subtraction_suggestions,
        summary=summary,
        errors=tuple(errors),
        effective_max=evaluation.effective_max,
        nits=nits,
        scores=evaluation.scores,
        calibrated_reason=evaluation.calibrated_reason,
    )


_SYMPTOM_DISPUTE_RE = re.compile(
    r"(?<!scope )\bnarrow(?:ed|ing)\b"
    r"(?!\s+(?:(?:the|its|this|pr)\s+)*(?:scope|diff|change|fix|pr|patch)\b(?!\s+of\b))"
    r"|\brefram(?:ed|ing)\b|\bsymptom\s+(?:changed|narrowed|shifted)\b"
    r"|\boriginal\s+symptom\b|\bdifferent\s+bug\b|\bpost[- ]hoc\b|\bdisputed_contract\b",
    re.IGNORECASE,
)
_BENIGN_REGRESSION_RE = re.compile(
    r"\b(?:no|zero|without|avoid(?:s|ed|ing)?|prevent(?:s|ed|ing)?)\s+regressions?\b"
    r"|\b(?:not|isn['’]t)\s+a\s+regression\b"
    r"|(?<!not )(?<!never )\b(?:fixes|fixed|resolves|resolved)\s+(?:(?:a|an|the|this|that)\s+)?regressions?\b"
    r"|\bregression\s+tests?\b(?!(?:\s+cases?)?\s*\?\s*no\b)",
    re.IGNORECASE,
)
_REGRESSION_RE = re.compile(
    r"\bregressions?\b|\bbreaks?\s+existing\b|\blegitimate[- ]usage\s+breakage\b",
    re.IGNORECASE,
)


def text_items(value: Any) -> list[str]:
    """Normalize a str / list-of-str / None field to its non-blank strings, text unmodified."""
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, str) and item.strip()]
    return []


def quote_verbatim(text: str, prefix: str = "> ") -> list[str]:
    """Blockquote text line by line without altering its wording."""
    return [f"{prefix}{line}" for line in re.split(r"\r\n|\r|\n", text)]


def build_controversy_banner(attempts: Sequence[dict[str, Any]] | None) -> str:
    """Return a Markdown red-flag banner quoting reviewer dissent verbatim, or '' for clean runs."""
    triggers: list[str] = []
    quotes: list[str] = []
    for entry in attempts or ():
        summary = text_items(entry.get("summary"))
        dissent = [t for key in ("dissent_verbatim", "vetoes", "blocking_issues") for t in text_items(entry.get(key))]
        corpus = "\n".join([*summary, *dissent])
        reg_corpus = _BENIGN_REGRESSION_RE.sub(" ", corpus)
        found: list[str] = []

        verdict_a = entry.get("verdict")
        verdict_b = entry.get("angle_b_verdict")
        hits = text_items(entry.get("failure_mode_hits"))
        if verdict_a in ("FIX_FIRST", "FIX", "DROP"):
            found.append(f"Angle A verdict was `{verdict_a}`")
        if verdict_b in ("FIX_FIRST", "DROP"):
            found.append(f"Angle B verdict was `{verdict_b}`")
        if hits:
            found.append(f"failure mode hit(s): {', '.join(f'`{h}`' for h in hits)}")
        reach = entry.get("caller_reachability")
        if reach and reach != "verified":
            found.append(f"caller reachability is `{' '.join(str(reach).split())}`, not `verified`")
        if _SYMPTOM_DISPUTE_RE.search(corpus):
            found.append("symptom was narrowed, reframed or disputed")
        if _REGRESSION_RE.search(reg_corpus):
            found.append("potential regression flagged")
        score = entry.get("score_total")
        eff_max = entry.get("effective_max")
        if type(eff_max) is not int or eff_max <= 0:
            eff_max = 100
        if type(score) is int and score * 100 < 85 * eff_max:
            found.append(f"score `{score}/{eff_max}` is below 85% of the effective maximum")
        if not found:
            continue

        round_num = entry.get("round_num")
        label = f"Round {round_num}" if round_num is not None else "Review"
        verdicts = [
            f"{name} `{verdict}`"
            for name, verdict in (("Angle A", entry.get("verdict")), ("Angle B", entry.get("angle_b_verdict")))
            if verdict
        ]
        if verdicts:
            label = f"{label} ({', '.join(verdicts)})"
        triggers.extend(f"> - {label}: {reason}" for reason in found)

        summary_text = "\n".join(summary)
        summary_reg_text = _BENIGN_REGRESSION_RE.sub(" ", summary_text)
        if not dissent or _SYMPTOM_DISPUTE_RE.search(summary_text) or _REGRESSION_RE.search(summary_reg_text):
            dissent = [*dissent, *summary]
        if dissent:
            quotes += [">", f"> {label}:"]
            for text in dict.fromkeys(dissent):
                quotes += [">", *quote_verbatim(text, "> > ")]
    if not triggers:
        return ""
    lines = [
        "> [!WARNING]",
        "> **Controversy Transparency Banner — Audit Dissent Recorded**",
        ">",
        "> **Triggers:**",
        *triggers,
    ]
    if quotes:
        lines += [">", "> **Reviewer dissent (verbatim):**", *quotes]
    return "\n".join(lines)
