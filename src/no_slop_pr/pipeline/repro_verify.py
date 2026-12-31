"""Reverse reproduction check: changed tests must fail without the production change."""

from __future__ import annotations

import os
import re
import shutil
import signal
import stat
import tempfile
import threading
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from types import FrameType
from typing import Any, TextIO

from no_slop_pr.agent_runner import AgentExecResult, run_local_command
from no_slop_pr.checks.diff import classify_file, parse_unified_diff
from no_slop_pr.config import ConfigError, ReproVerifyConfig
from no_slop_pr.git_ops import (
    GitError,
    create_detached_worktree,
    get_deleted_paths,
    get_merge_base,
    get_numstat,
    get_repo_root,
    get_unified_diff,
    hash_files,
    is_inside_repo,
    read_file_at_ref,
    remove_worktree,
    resolve_commit_sha,
    run_git,
)
from no_slop_pr.models import AgentError, Finding, err, notice, warn

CONTROL_MARKER = b")]}<<<<<<< no-slop-pr syntax control\n"

_CHECKOUT_CHUNK = 100
_MISSING_HASH = "<missing>"
_REDACTED = "[LOCAL_PATH]"
_TAIL_CHARS = 500
_TEST_ROLES = ("test", "support")

_Verdict = tuple[str, str, str]
_TestId = tuple[str, str]


_TERMINATION_SIGNALS: tuple[signal.Signals, ...] = tuple(
    getattr(signal, name) for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)
)


class ReproTerminated(BaseException):
    """Raised on SIGTERM or SIGHUP so cleanup handlers run before the process stops."""

    def __init__(self, message: str = "SIGTERM", signum: int = signal.SIGTERM) -> None:
        super().__init__(message)
        self.signum = signum


class JUnitParseError(ValueError):
    """A JUnit report that is missing or cannot be trusted."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class _Inconclusive(Exception):
    """Ends verification early with an INCONCLUSIVE verdict."""

    def __init__(self, reason: str, evidence: str) -> None:
        super().__init__(evidence)
        self.reason = reason
        self.evidence = evidence


# Globs


def _translate_char_class(text: str, start: int) -> tuple[str, int]:
    """Translate the bracket expression at start; an unclosed bracket is literal."""
    body_start = start + 1
    negated = text[body_start : body_start + 1] in ("!", "^")
    if negated:
        body_start += 1
    end = text.find("]", body_start + 1)
    if end < 0:
        return r"\[", start + 1
    body = re.sub(r"([\[\]&~|^])", r"\\\1", text[body_start:end])
    return f"(?!/)[{'^' if negated else ''}{body}]", end + 1


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a path glob in which `**` crosses directory boundaries."""
    text = pattern.replace("\\", "/").removeprefix("./")
    parts: list[str] = []
    pos = 0
    while pos < len(text):
        char = text[pos]
        if text.startswith("**", pos):
            starts_segment = pos == 0 or text[pos - 1] == "/"
            pos += 2
            if starts_segment and text.startswith("/", pos):
                parts.append("(?:[^/]+/)*")
                pos += 1
            else:
                parts.append(".*")
        elif char == "[":
            translated, pos = _translate_char_class(text, pos)
            parts.append(translated)
        else:
            parts.append({"*": "[^/]*", "?": "[^/]"}.get(char, re.escape(char)))
            pos += 1
    try:
        return re.compile(rf"\A{''.join(parts)}\Z", re.DOTALL)
    except re.error as exc:
        raise ConfigError(f"invalid glob pattern {pattern!r}: {exc}") from exc


# Redaction

_PATH_NAME = r"[^\\/\s'\"`:;,)]+"
_PATH_TAIL = r"[^\s'\"`:;,)]*"
_LOCAL_PATH_RES = (
    re.compile(rf"/(?:Users)/{_PATH_NAME}(?:/{_PATH_TAIL})?"),
    re.compile(rf"/(?:home)/(?!(?:node|runner|vscode|app)/){_PATH_NAME}(?:/{_PATH_TAIL})?"),
    re.compile(
        rf"\b[A-Z]:[\\/]+(?:Users)[\\/]+(?:[^\\/:\r\n]+(?=[\\/])|{_PATH_NAME})"
        rf"(?:[\\/]{_PATH_TAIL})?",
        re.IGNORECASE,
    ),
)


def redact_local_paths(text: str) -> str:
    """Replace paths that identify a local user account."""
    home = os.path.expanduser("~")
    if os.path.isabs(home) and os.path.dirname(home) != home:
        text = re.sub(
            rf"(?<![\w.-]){re.escape(home)}(?![\w-])(?:[\\/]{_PATH_TAIL})?", _REDACTED, text
        )
    for pattern in _LOCAL_PATH_RES:
        text = pattern.sub(_REDACTED, text)
    return text


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_local_paths(value)
    if isinstance(value, dict):
        return {key: _redact_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_value(item) for item in value]
    return value


_ANSI_RE = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|(?:\x1b[\]PX^_]|[\x90\x98\x9d-\x9f])[^\x07\x1b\x9c\n]*(?:\x07|\x1b\\|\x9c)?"
    r"|\x1b[ -/]*[0-~]"
)
_CONTROL_RE = re.compile(
    r"[\x00-\x08\x0e-\x1b\x7f-\x84\x86-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]"
)


def _plain_line(text: str) -> str:
    """Reduce untrusted output to one line without terminal control characters."""
    return " ".join(_CONTROL_RE.sub("", _ANSI_RE.sub("", text)).split())


def _emit_tail(stream: TextIO | None, label: str, text: str) -> None:
    """Write the redacted end of a failing command's stderr to the stream."""
    if stream is None:
        return
    tail = redact_local_paths(_plain_line(text)[-4 * _TAIL_CHARS :]).strip()[-_TAIL_CHARS:]
    if tail:
        with suppress(OSError):
            stream.write(f"[repro-verify untrusted stderr tail] [{_plain_line(label)}]: {tail}\n")


# Result


@dataclass(frozen=True)
class ReproVerifyResult:
    """Verdict and structured run metadata; never holds raw command output."""

    status: str
    reason: str
    evidence: str
    merge_base: str
    head_sha: str
    runs: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe, redacted representation."""
        return {
            "status": self.status,
            "reason": self.reason,
            "evidence": redact_local_paths(self.evidence),
            "merge_base": self.merge_base,
            "head_sha": self.head_sha,
            "runs": [_redact_value(run) for run in self.runs],
        }

    def to_findings(self, kind: str | None = None) -> list[Finding]:
        """Convert the verdict to findings; an insensitive test is an error only for fixes."""
        findings: list[Finding] = []
        code = f"REPRO_{self.status}"
        evidence = redact_local_paths(self.evidence)
        message = f"CHK-REPRO-REVERSE: {self.status} ({self.reason}): {evidence}"
        if self.status == "NOT_SENSITIVE" and kind == "fix":
            err(findings, code, message)
        elif self.status in ("NOT_SENSITIVE", "INCONCLUSIVE"):
            warn(findings, code, message)
        else:
            notice(findings, code, message)
        return findings


# JUnit

_OUTCOME_RANK = {"pass": 0, "skip": 1, "fail": 2, "error": 3}
_IMPORT_ERROR_MARKERS = ("collection", "importerror", "syntaxerror", "modulenotfounderror")


@dataclass(frozen=True)
class JUnitSummary:
    """Per-testcase outcomes from one JUnit report."""

    outcomes: dict[_TestId, str]
    collection_error_ids: frozenset[_TestId] = frozenset()
    has_collection_error: bool = False

    def ids_with(self, *wanted: str) -> set[_TestId]:
        """Return testcase IDs with a wanted outcome, excluding collection errors."""
        return {
            key
            for key, outcome in self.outcomes.items()
            if outcome in wanted and key not in self.collection_error_ids
        }

    def to_dict(self) -> dict[str, Any]:
        """Return counts only."""
        counts = Counter(self.outcomes.values())
        return {
            "status": "ok",
            "tests": len(self.outcomes),
            "passed": counts["pass"],
            "failed": counts["fail"],
            "errors": counts["error"],
            "skipped": counts["skip"],
            "collection_error": self.has_collection_error,
        }


def _is_within(path: Path, root: Path) -> bool:
    resolved = Path(os.path.realpath(path))
    resolved_root = Path(os.path.realpath(root))
    return resolved == resolved_root or resolved_root in resolved.parents


def _local_name(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _error_count(element: ET.Element) -> int:
    try:
        return int(element.get("errors", "0"))
    except ValueError:
        return 0


def _case_outcome(case: ET.Element) -> str:
    children = {_local_name(child) for child in case}
    for tag, outcome in (("error", "error"), ("failure", "fail"), ("skipped", "skip")):
        if tag in children:
            return outcome
    return "pass"


def _is_collection_error(case: ET.Element) -> bool:
    has_class = bool(case.get("classname", "").strip())
    for child in case:
        if _local_name(child) != "error":
            continue
        summary = f"{child.get('message', '')} {child.get('type', '')}".lower()
        if "collection" in summary:
            return True
        detail = f"{summary} {child.text or ''}".lower()
        if not has_class and any(marker in detail for marker in _IMPORT_ERROR_MARKERS):
            return True
    return False


def _read_junit_bytes(xml_path: Path, worktree_root: Path, max_bytes: int) -> bytes:
    try:
        mode = os.lstat(xml_path).st_mode
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise JUnitParseError("junit_missing", "JUnit report was not written") from exc
    except OSError as exc:
        raise JUnitParseError("junit_invalid", "JUnit report is not readable") from exc
    if not stat.S_ISREG(mode):
        raise JUnitParseError("junit_invalid", "JUnit report is not a regular file")
    if not _is_within(xml_path, worktree_root):
        raise JUnitParseError("junit_invalid", "JUnit report resolves outside the worktree")
    try:
        with open(xml_path, "rb") as handle:
            data = handle.read(max_bytes + 1)
    except OSError as exc:
        raise JUnitParseError("junit_invalid", "JUnit report is not readable") from exc
    if len(data) > max_bytes:
        raise JUnitParseError("junit_invalid", f"JUnit report exceeds {max_bytes} bytes")
    return data


def parse_junit_xml(
    xml_path: Path, worktree_root: Path, *, max_bytes: int = 10 * 1024 * 1024
) -> JUnitSummary:
    """Parse an untrusted JUnit report; raise JUnitParseError if it is missing or unsafe."""
    data = _read_junit_bytes(xml_path, worktree_root, max_bytes)
    upper = data.upper()
    # NUL bytes mean UTF-16/32, which would hide a DTD from the byte search.
    if b"\0" in data or b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        raise JUnitParseError("junit_invalid", "JUnit report has a DTD or unsupported encoding")
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, LookupError, ValueError) as exc:
        raise JUnitParseError("junit_invalid", "JUnit report is not well-formed XML") from exc
    if _local_name(root) not in ("testsuite", "testsuites"):
        raise JUnitParseError("junit_invalid", "JUnit report has an unexpected root element")

    outcomes: dict[_TestId, str] = {}
    collection_ids: set[_TestId] = set()
    suite_error = False
    for element in root.iter():
        tag = _local_name(element)
        if tag in ("testsuite", "testsuites"):
            children = {_local_name(child) for child in element}
            if not children & {"testsuite", "testcase"} and _error_count(element) > 0:
                suite_error = True
        elif tag == "testcase":
            key = (element.get("classname", "").strip(), element.get("name", ""))
            outcome = _case_outcome(element)
            if _is_collection_error(element):
                collection_ids.add(key)
            if _OUTCOME_RANK[outcome] >= _OUTCOME_RANK[outcomes.get(key, "pass")]:
                outcomes[key] = outcome
    return JUnitSummary(outcomes, frozenset(collection_ids), suite_error or bool(collection_ids))


# Rust test-code detection

_RUST_TOKEN_RE = re.compile(
    r'''
    (?P<line>//[^\n]*)
    | (?P<block>/\*)
    | (?P<raw>(?:br|cr|r)(?P<hashes>\#*)")
    | (?P<string>[bc]?"[^"\\]*(?:\\.[^"\\]*)*")
    | (?P<char>b?'(?:\\(?:u\{[0-9A-Fa-f_]*\}|x[0-9A-Fa-f]{2}|.)|[^'\\\n])')
    | (?P<word>\w+)
    ''',
    re.VERBOSE | re.DOTALL,
)
_RUST_COMMENT_EDGE_RE = re.compile(r"/\*|\*/")
_RUST_BRACKET_RE = re.compile(r"[()\[\]{}]")
_RUST_ATTR_RE = re.compile(r"#\s*(!?)\s*\[")
_RUST_NEXT_ATTR_RE = re.compile(r"\s*#\s*\[")
_RUST_CFG_RE = re.compile(r"\s*cfg\s*\(")
_RUST_NOT_RE = re.compile(r"\bnot\s*\(")
_RUST_VISIBILITY = r"\s*(?:pub(?:\s*\([^)]*\))?\s+)?"
_RUST_STATEMENT_RE = re.compile(
    _RUST_VISIBILITY
    + r"(?:use|static|let|type|extern\s+crate|const(?!\s+(?:async|unsafe|extern|fn)\b))\b"
)
_RUST_ITEM_RE = re.compile(
    _RUST_VISIBILITY
    + r"(?:(?:const|async|unsafe|extern|fn|impl|trait|mod|struct|enum)\b|union\s+\w|[\w:]+\s*!)"
)


def _rust_comment_end(source: str, start: int) -> int:
    depth = 0
    for edge in _RUST_COMMENT_EDGE_RE.finditer(source, start):
        depth += 1 if edge.group() == "/*" else -1
        if depth == 0:
            return edge.end()
    return len(source)


def _mask_rust_source(source: str) -> str:
    """Blank comments and literals while preserving offsets and newlines."""
    parts: list[str] = []
    pos = 0
    while match := _RUST_TOKEN_RE.search(source, pos):
        parts.append(source[pos : match.start()])
        end = match.end()
        if match.lastgroup == "word":
            parts.append(match.group())
            pos = end
            continue
        if match.lastgroup == "block":
            end = _rust_comment_end(source, match.start())
        elif match.lastgroup == "raw":
            closer = '"' + match["hashes"]
            found = source.find(closer, end)
            end = len(source) if found < 0 else found + len(closer)
        parts.append(re.sub(r"[^\n]", " ", source[match.start() : end]))
        pos = end
    parts.append(source[pos:])
    return "".join(parts)


def _rust_group_end(masked: str, start: int) -> int:
    """Return the offset just past the bracket group that opens at start."""
    depth = 0
    for bracket in _RUST_BRACKET_RE.finditer(masked, start):
        depth += 1 if bracket.group() in "([{" else -1
        if depth == 0:
            return bracket.end()
    return len(masked)


def _is_test_cfg(attribute: str) -> bool:
    """Report whether a masked attribute body enables code for test builds."""
    if _RUST_CFG_RE.match(attribute) is None:
        return False
    while negated := _RUST_NOT_RE.search(attribute):
        group_end = _rust_group_end(attribute, negated.end() - 1)
        attribute = attribute[: negated.start()] + attribute[group_end:]
    return re.search(r"\btest\b", attribute) is not None


def _rust_item_end(masked: str, start: int) -> int:
    """Return the offset just past the item that follows an attribute."""
    pos = start
    while attribute := _RUST_NEXT_ATTR_RE.match(masked, pos):
        pos = _rust_group_end(masked, attribute.end() - 1)
    is_statement = _RUST_STATEMENT_RE.match(masked, pos) is not None
    is_item = is_statement or _RUST_ITEM_RE.match(masked, pos) is not None
    while pos < len(masked):
        char = masked[pos]
        if char in "([{":
            pos = _rust_group_end(masked, pos)
            if char == "{" and not is_statement:
                return pos
            continue
        if char in ")]}":
            return pos
        pos += 1
        if char == ";" or (char == "," and not is_item):
            return pos
    return pos


def _rust_test_ranges(source: str) -> list[tuple[int, int]]:
    """Return inclusive 1-based line ranges compiled only for tests."""
    masked = _mask_rust_source(source)
    ranges: list[tuple[int, int]] = []
    pos = 0
    while match := _RUST_ATTR_RE.search(masked, pos):
        body_start = match.end()
        pos = _rust_group_end(masked, body_start - 1)
        if not _is_test_cfg(masked[body_start : pos - 1]):
            continue
        if match.group(1):
            return [(1, masked.count("\n") + 1)]
        pos = _rust_item_end(masked, pos)
        first = masked.count("\n", 0, match.start()) + 1
        last = masked.count("\n", 0, pos - 1) + 1
        ranges.append((first, last))
    return ranges


def _touches_rust_tests(source: str | None, lines: Sequence[tuple[int, str]]) -> bool:
    if not lines:
        return False
    if any("cfg" in text and _rust_test_ranges(text) for _, text in lines):
        return True
    ranges = _rust_test_ranges(source or "")
    return any(first <= number <= last for number, _ in lines for first, last in ranges)


def detect_rust_mixed_prod_test(
    repo: str, merge_base: str, head_sha: str, prod_paths: Sequence[str]
) -> str | None:
    """Return the first changed Rust file whose inline test code was edited."""
    rust_paths = {path for path in prod_paths if path.endswith(".rs")}
    if not rust_paths:
        return None
    old_paths = {
        entry.path: entry.old_path
        for entry in get_numstat(repo, merge_base, head_sha)
        if entry.old_path
    }
    for file_diff in parse_unified_diff(get_unified_diff(repo, merge_base, head_sha)):
        path = file_diff.path
        if path not in rust_paths:
            continue
        added = [(line.line_no, line.text) for hunk in file_diff.hunks for line in hunk.added]
        removed = [(line.line_no, line.text) for hunk in file_diff.hunks for line in hunk.removed]
        if _touches_rust_tests(read_file_at_ref(repo, head_sha, path), added):
            return path
        old_path = old_paths.get(path, path)
        if _touches_rust_tests(read_file_at_ref(repo, merge_base, old_path), removed):
            return path
    return None


# Change planning and validation


@dataclass(frozen=True)
class _ChangePlan:
    prod_paths: tuple[str, ...]
    control_paths: tuple[str, ...]
    overlay_paths: tuple[str, ...]
    remove_paths: tuple[str, ...]
    has_test_changes: bool


def _plan_changes(
    repo_root: str, merge_base: str, head_sha: str, cfg: ReproVerifyConfig
) -> _ChangePlan:
    """Split changed paths into production files and test files to overlay or remove."""
    support = [glob_to_regex(pattern) for pattern in cfg.support_globs]
    tests = [glob_to_regex(pattern) for pattern in cfg.test_globs]

    def role_of(path: str) -> str:
        if any(regex.match(path) for regex in support):
            return "support"
        if any(regex.match(path) for regex in tests):
            return "test"
        return classify_file(path)

    deleted = get_deleted_paths(repo_root, merge_base, head_sha)
    prod: list[str] = []
    control: list[str] = []
    overlay: set[str] = set()
    remove: set[str] = set()
    has_test_changes = False
    for entry in get_numstat(repo_root, merge_base, head_sha):
        path = entry.path
        old_path = entry.old_path if entry.old_path != path else None
        role = role_of(path)
        old_role = role_of(old_path) if old_path else role
        has_test_changes = has_test_changes or "test" in (role, old_role)
        if role in _TEST_ROLES:
            (remove if path in deleted else overlay).add(path)
        elif role == "prod":
            prod.append(path)
            if old_role not in _TEST_ROLES:
                control.append(old_path or path)
        if old_path and old_role in _TEST_ROLES:
            remove.add(old_path)
        elif old_path and old_role == "prod" and role != "prod":
            prod.append(old_path)
            control.append(old_path)

    # A removed file that became a directory is replaced by the overlay checkout itself.
    overlay_dirs = {parent.as_posix() for path in overlay for parent in PurePosixPath(path).parents}
    remove -= overlay | overlay_dirs
    return _ChangePlan(
        prod_paths=tuple(dict.fromkeys(prod)),
        control_paths=tuple(
            path for path in dict.fromkeys(control) if path not in overlay and path not in remove
        ),
        overlay_paths=tuple(sorted(overlay)),
        remove_paths=tuple(sorted(remove)),
        has_test_changes=has_test_changes,
    )


_STRING_OVERRIDES = ("setup_cmd", "build_cmd", "test_cmd", "junit_path")
_INT_OVERRIDE_MINIMUMS = {"timeout_sec": 1, "reruns": 0}


def _apply_overrides(cfg: ReproVerifyConfig, overrides: dict[str, Any] | None) -> ReproVerifyConfig:
    """Return cfg with validated overrides applied; None values mean "not set"."""
    updates: dict[str, Any] = {}
    for key, value in (overrides or {}).items():
        if key not in _STRING_OVERRIDES and key not in _INT_OVERRIDE_MINIMUMS:
            raise ConfigError(f"unknown repro_verify override: {key}")
        if value is None:
            continue
        if key in _STRING_OVERRIDES:
            if not isinstance(value, str) or not value.strip():
                raise ConfigError(f"repro_verify.{key} override must be a non-empty string")
        else:
            minimum = _INT_OVERRIDE_MINIMUMS[key]
            if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                raise ConfigError(f"repro_verify.{key} override must be an integer >= {minimum}")
        updates[key] = value
    return replace(cfg, **updates)


def _normalize_junit_path(raw: str) -> str:
    text = raw.strip().replace("\\", "/")
    if not text:
        return ""
    normalized = PurePosixPath(text).as_posix()
    is_absolute = text.startswith("/") or re.match(r"[A-Za-z]:", text) is not None
    if is_absolute or normalized == "." or ".." in text.split("/"):
        raise ConfigError(f"repro_verify.junit_path must be a relative path inside the repo: {raw}")
    return normalized


def _check_workspace_location(repo_root: str, workdir: str | os.PathLike[str] | None) -> None:
    temp_dir = os.path.realpath(tempfile.gettempdir())
    if is_inside_repo(repo_root, temp_dir):
        raise ConfigError(f"temporary directory must be outside repository: {temp_dir}")
    if workdir is None:
        return
    if os.path.lexists(workdir):
        raise ConfigError(f"--repro-workdir path already exists: {os.fspath(workdir)}")
    if is_inside_repo(repo_root, os.path.realpath(workdir)):
        raise ConfigError(f"--repro-workdir must be outside repository: {os.fspath(workdir)}")


# Workspace lifecycle


def _raise_terminated(signum: int, frame: FrameType | None) -> None:
    raise ReproTerminated(signal.Signals(signum).name, signum)


@contextmanager
def _signals_held() -> Iterator[None]:
    """Delay SIGINT, SIGTERM, and SIGHUP until the block ends."""
    if not hasattr(signal, "pthread_sigmask"):
        yield
        return
    previous = signal.pthread_sigmask(
        signal.SIG_BLOCK, {signal.SIGINT, *_TERMINATION_SIGNALS}
    )
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def _add_owner_access(path: str | os.PathLike[str]) -> None:
    with suppress(OSError):
        mode = os.lstat(path).st_mode
        if stat.S_ISDIR(mode):
            os.chmod(path, stat.S_IMODE(mode) | stat.S_IRWXU)
        elif os.name == "nt" and stat.S_ISREG(mode):
            os.chmod(path, stat.S_IMODE(mode) | stat.S_IWUSR)


def _make_tree_writable(root: Path) -> None:
    """Make a tree deletable without following symlinks.

    POSIX deletion needs only directory permissions. File modes stay untouched there because
    a file may be hard-linked to a package cache outside the tree.
    """
    if root.is_symlink():
        return
    _add_owner_access(root)
    for current, dirnames, filenames in os.walk(root):
        for name in (*dirnames, *filenames):
            _add_owner_access(os.path.join(current, name))


def _is_registered(repo_root: str, path: Path) -> bool:
    code, out, _ = run_git(repo_root, ["worktree", "list", "--porcelain"], strip_git_env=True)
    if code != 0:
        return os.path.lexists(path)
    return f"worktree {path.as_posix()}" in out.splitlines()


def _discard_worktree(repo_root: str, path: Path) -> bool:
    """Unregister one worktree, escalating on failure; return whether it is gone."""
    for attempt in range(3):
        if not _is_registered(repo_root, path):
            return True
        if attempt > 0:
            # An interrupted `git worktree add` leaves its worktree locked.
            run_git(repo_root, ["worktree", "unlock", str(path)], strip_git_env=True)
            _make_tree_writable(path)
        if attempt == 2:
            shutil.rmtree(path, ignore_errors=True)
        with suppress(GitError):
            remove_worktree(repo_root, path, force=True)
    return not _is_registered(repo_root, path)


def _remove_workspace(repo_root: str, root_dir: Path, stream: TextIO | None) -> None:
    unregistered = [_discard_worktree(repo_root, root_dir / name) for name in ("B1", "H")]
    if os.path.lexists(root_dir):
        _make_tree_writable(root_dir)
        shutil.rmtree(root_dir, ignore_errors=True)
    if not all(unregistered) or os.path.lexists(root_dir):
        _emit_tail(stream, "cleanup", f"could not fully remove {root_dir}")


def _create_root_dir(workdir: str | os.PathLike[str] | None) -> Path:
    if workdir is None:
        return Path(os.path.realpath(tempfile.mkdtemp(prefix="no-slop-pr-repro-")))
    root_dir = Path(os.path.realpath(workdir))
    try:
        os.makedirs(root_dir, exist_ok=False)
    except OSError as exc:
        raise ConfigError(
            f"cannot create --repro-workdir {os.fspath(workdir)}: {exc.strerror}"
        ) from exc
    return root_dir


@contextmanager
def _workspace(
    repo_root: str, workdir: str | os.PathLike[str] | None, stream: TextIO | None
) -> Iterator[Path]:
    """Yield a private directory, then remove it and its worktrees whatever happened."""
    saved: dict[signal.Signals, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for signum in (*_TERMINATION_SIGNALS, signal.SIGINT):
            saved[signum] = signal.getsignal(signum) or signal.SIG_DFL
        for signum in _TERMINATION_SIGNALS:
            # Respect `nohup` (SIGHUP already ignored).
            if signum == signal.SIGTERM or saved[signum] != signal.SIG_IGN:
                signal.signal(signum, _raise_terminated)
    root_dir: Path | None = None
    try:
        root_dir = _create_root_dir(workdir)
        yield root_dir
    finally:
        for signum in saved:
            signal.signal(signum, signal.SIG_IGN)
        try:
            if root_dir is not None:
                _remove_workspace(repo_root, root_dir, stream)
        finally:
            for signum, handler in saved.items():
                signal.signal(signum, handler)


# Execution


def _unlink_inside(root: Path, rel_path: str) -> bool:
    """Unlink a file or symlink below root; return False if its parent escapes root."""
    target = root / rel_path
    if not _is_within(target.parent, root):
        return False
    if not os.path.lexists(target) or (target.is_dir() and not target.is_symlink()):
        return True
    try:
        target.unlink()
    except PermissionError:
        _add_owner_access(target.parent)
        _add_owner_access(target)
        target.unlink()
    return True


class _Session:
    """Runs the configured commands and records metadata without keeping their output."""

    def __init__(
        self,
        cfg: ReproVerifyConfig,
        junit_path: str,
        child_tmp: Path,
        runs: list[dict[str, Any]],
        stream: TextIO | None,
    ) -> None:
        self.cfg = cfg
        self.junit_path = junit_path
        self.runs = runs
        self.stream = stream
        self.env = {name: str(child_tmp) for name in ("TMPDIR", "TMP", "TEMP")}
        self.locked_tree: Path | None = None
        self.locked_hashes: dict[str, str] = {}

    def lock(self, worktree: Path, rel_paths: Sequence[str]) -> None:
        """Record hashes that must not change; the JUnit report is rewritten by design."""
        paths = sorted(set(rel_paths) - {self.junit_path})
        self.locked_tree = worktree
        self.locked_hashes = hash_files(worktree, paths)

    def run(
        self, worktree: Path, label: str, stage: str, command: str, run_index: int = 0
    ) -> AgentExecResult:
        try:
            result = run_local_command(
                command,
                str(worktree),
                self.cfg.timeout_sec,
                strip_sensitive_env=True,
                reap_group=True,
                env_overrides=self.env,
            )
        except AgentError as exc:
            _emit_tail(self.stream, f"{label} {stage}", str(exc))
            raise _Inconclusive(
                "command_launch_failed", f"{label} {stage} command could not be started"
            ) from exc
        self.runs.append(
            {
                "worktree": label,
                "stage": stage,
                "run_index": run_index,
                "exit_code": result.exit_code,
                "timed_out": result.timed_out,
                "duration_s": round(result.duration_s, 3),
            }
        )
        if result.timed_out or result.exit_code != 0:
            _emit_tail(self.stream, f"{label} {stage}", result.stderr)
        return result

    def guard(self, worktree: Path, label: str, stage: str, result: AgentExecResult) -> None:
        """Stop when a command changed the overlaid tests or ran out of time."""
        if worktree == self.locked_tree:
            if hash_files(worktree, list(self.locked_hashes)) != self.locked_hashes:
                raise _Inconclusive(
                    "test_file_tampered", f"{label} {stage} command modified the overlaid test files"
                )
        if result.timed_out:
            raise _Inconclusive(
                "timeout", f"{label} {stage} command exceeded {self.cfg.timeout_sec}s"
            )

    def prepare(self, worktree: Path, label: str, side: str) -> None:
        for stage, command in (("setup", self.cfg.setup_cmd), ("build", self.cfg.build_cmd)):
            if not command.strip():
                continue
            result = self.run(worktree, label, stage, command)
            self.guard(worktree, label, stage, result)
            if result.exit_code != 0:
                raise _Inconclusive(
                    f"{side}_{stage}_failed", f"{label} {stage} command exited {result.exit_code}"
                )

    def clear_junit(self, worktree: Path) -> None:
        if self.junit_path and not _unlink_inside(worktree, self.junit_path):
            raise _Inconclusive("junit_invalid", "junit_path resolves outside the worktree")

    def _load_junit(self, worktree: Path) -> JUnitSummary | JUnitParseError:
        try:
            summary = parse_junit_xml(worktree / self.junit_path, worktree)
        except JUnitParseError as exc:
            self.runs[-1]["junit"] = {"status": exc.reason}
            return exc
        self.runs[-1]["junit"] = summary.to_dict()
        return summary

    def run_tests(
        self, worktree: Path, label: str
    ) -> tuple[bool, list[JUnitSummary | JUnitParseError]]:
        """Run the test command with reruns; return whether it passed and any reports."""
        passed: list[bool] = []
        reports: list[JUnitSummary | JUnitParseError] = []
        for index in range(1 + self.cfg.reruns):
            self.clear_junit(worktree)
            result = self.run(worktree, label, "test", self.cfg.test_cmd, index)
            if self.junit_path:
                reports.append(self._load_junit(worktree))
            self.guard(worktree, label, "test", result)
            passed.append(result.exit_code == 0)
        if len(set(passed)) > 1:
            raise _Inconclusive(
                "inconsistent_reruns", f"{label} passed {sum(passed)} of {len(passed)} test runs"
            )
        return passed[0], reports


def _overlay_tests(head_tree: Path, base_tree: Path, head_sha: str, plan: _ChangePlan) -> None:
    """Make the merge-base worktree carry exactly the head version of the test files."""
    for start in range(0, len(plan.overlay_paths), _CHECKOUT_CHUNK):
        chunk = plan.overlay_paths[start : start + _CHECKOUT_CHUNK]
        args = ["-c", "core.quotePath=false", "-c", "core.hooksPath=/dev/null"]
        args += ["checkout", head_sha, "--", *(f":(literal){path}" for path in chunk)]
        code, _, stderr = run_git(str(base_tree), args, strip_git_env=True)
        if code != 0:
            raise GitError(f"could not overlay test files: {stderr.strip()}")
    for path in plan.remove_paths:
        if not _unlink_inside(base_tree, path):
            raise _Inconclusive("worktree_error", "a removed test path resolves outside B1")

    overlaid = hash_files(head_tree, plan.overlay_paths) == hash_files(
        base_tree, plan.overlay_paths
    )
    removed = all(
        value == _MISSING_HASH
        for tree in (head_tree, base_tree)
        for value in hash_files(tree, plan.remove_paths).values()
    )
    if not overlaid or not removed:
        raise _Inconclusive("worktree_error", "test files in B1 do not match the head commit")


def _base_failed_verdict(
    session: _Session,
    head_reports: Sequence[JUnitSummary | JUnitParseError],
    base_reports: Sequence[JUnitSummary | JUnitParseError],
) -> _Verdict:
    """Decide whether the merge-base failure shows that the tests detect the change."""
    if not session.junit_path:
        if not session.cfg.build_cmd.strip():
            raise _Inconclusive(
                "insufficient_signal",
                "tests fail on the merge base, but without build_cmd or junit_path "
                "a build error cannot be ruled out",
            )
        return (
            "VERIFIED",
            "build_and_test_mismatch",
            "the build passes on both sides; tests pass on head and fail on the merge base",
        )

    summaries: dict[str, list[JUnitSummary]] = {"H": [], "B1": []}
    for label, reports in (("B1", base_reports), ("H", head_reports)):
        for report in reports:
            if isinstance(report, JUnitParseError):
                raise _Inconclusive(report.reason, f"{label} test run: {report}")
            summaries[label].append(report)
    head_passes = set.intersection(*(item.ids_with("pass") for item in summaries["H"]))
    base_failures = set.intersection(*(item.ids_with("fail", "error") for item in summaries["B1"]))
    transitions = head_passes & base_failures
    if transitions:
        return (
            "VERIFIED",
            "junit_testcase_transition",
            f"{len(transitions)} testcase(s) pass on head and fail on the merge base",
        )
    if any(item.has_collection_error for item in summaries["B1"]):
        raise _Inconclusive(
            "junit_collection_error", "merge-base tests failed during collection, not execution"
        )
    raise _Inconclusive(
        "junit_no_transition", "no testcase passes on head and fails on the merge base"
    )


def _control_targets(base_tree: Path, control_paths: Sequence[str]) -> list[Path]:
    targets: list[Path] = []
    for rel_path in control_paths:
        path = base_tree / rel_path
        try:
            mode = os.lstat(path).st_mode
        except OSError:
            continue
        if stat.S_ISREG(mode) and _is_within(path, base_tree):
            targets.append(path)
    return targets


def _restore_files(originals: dict[Path, tuple[bytes, int]]) -> bool:
    """Restore every file's bytes and mode; return False if any could not be restored."""
    restored = True
    with _signals_held():
        for path, (data, mode) in originals.items():
            try:
                if path.is_symlink():
                    path.unlink()
                elif path.exists():
                    os.chmod(path, mode | stat.S_IWUSR)
                path.write_bytes(data)
                os.chmod(path, mode)
            except OSError:
                restored = False
    return restored


def _control_verdict(session: _Session, base_tree: Path, control_paths: Sequence[str]) -> _Verdict:
    """Corrupt the changed production files to see whether the tests load them at all."""
    targets = _control_targets(base_tree, control_paths)
    if not targets:
        raise _Inconclusive(
            "control_no_eligible_files",
            "tests pass on the merge base and no changed production file exists there",
        )
    session.clear_junit(base_tree)
    originals: dict[Path, tuple[bytes, int]] = {}
    try:
        for path in targets:
            mode = stat.S_IMODE(os.lstat(path).st_mode)
            originals[path] = (path.read_bytes(), mode)
            if not mode & stat.S_IWUSR:
                os.chmod(path, mode | stat.S_IWUSR)
            path.write_bytes(CONTROL_MARKER)
        result = session.run(base_tree, "B1-control", "control", session.cfg.test_cmd)
    finally:
        restored = _restore_files(originals)
    session.guard(base_tree, "B1-control", "control", result)
    if not restored:
        raise _Inconclusive("worktree_error", "production files in B1 could not be restored")
    if result.exit_code == 0:
        raise _Inconclusive(
            "control_not_detected",
            "tests still pass with the changed production files corrupted, "
            "so they do not load those files from the worktree",
        )
    return (
        "NOT_SENSITIVE",
        "control_failed",
        "tests load the changed production files but pass without the change",
    )


def _verify(
    session: _Session,
    repo_root: str,
    root_dir: Path,
    plan: _ChangePlan,
    merge_base: str,
    head_sha: str,
) -> _Verdict:
    head_tree = create_detached_worktree(repo_root, root_dir / "H", head_sha)
    base_tree = create_detached_worktree(repo_root, root_dir / "B1", merge_base)
    _overlay_tests(head_tree, base_tree, head_sha, plan)
    session.lock(base_tree, (*plan.overlay_paths, *plan.remove_paths))

    session.prepare(head_tree, "H", "head")
    head_passed, head_reports = session.run_tests(head_tree, "H")
    if not head_passed:
        raise _Inconclusive("head_test_failed", "tests fail on the head commit")

    session.prepare(base_tree, "B1", "base")
    base_passed, base_reports = session.run_tests(base_tree, "B1")
    if base_passed:
        return _control_verdict(session, base_tree, plan.control_paths)
    return _base_failed_verdict(session, head_reports, base_reports)


def run_repro_verify(
    repo: str | os.PathLike[str],
    base_ref: str,
    head_ref: str,
    cfg: ReproVerifyConfig,
    *,
    kind: str | None = None,
    workdir: str | os.PathLike[str] | None = None,
    overrides: dict[str, Any] | None = None,
    stderr_stream: TextIO | None = None,
) -> ReproVerifyResult:
    """Check that the changed tests fail once the production change is taken away.

    `kind` does not affect the verdict; pass it to `ReproVerifyResult.to_findings`, which
    uses it to choose the severity.
    """
    effective_cfg = _apply_overrides(cfg, overrides)
    repo_root = get_repo_root(os.fspath(repo), strip_git_env=True)
    head_sha = resolve_commit_sha(repo_root, head_ref)
    merge_base = get_merge_base(repo_root, base_ref, head_sha)
    plan = _plan_changes(repo_root, merge_base, head_sha, effective_cfg)
    runs: list[dict[str, Any]] = []

    def result(status: str, reason: str, evidence: str) -> ReproVerifyResult:
        return ReproVerifyResult(
            status, reason, redact_local_paths(evidence), merge_base, head_sha, tuple(runs)
        )

    mixed_path = detect_rust_mixed_prod_test(repo_root, merge_base, head_sha, plan.prod_paths)
    if mixed_path is not None:
        return result(
            "INCONCLUSIVE",
            "mixed_prod_test_file",
            f"{mixed_path} changes inline #[cfg(test)] code, which cannot be separated by file",
        )
    if not plan.has_test_changes:
        return result("SKIPPED", "no_test_changes", "no test files changed")
    if not plan.prod_paths:
        return result("SKIPPED", "no_prod_changes", "no production files changed")
    if not effective_cfg.test_cmd.strip():
        raise ConfigError(
            "repro_verify.test_cmd is required when running verification "
            "with changed prod and test files"
        )
    junit_path = _normalize_junit_path(effective_cfg.junit_path)
    _check_workspace_location(repo_root, workdir)

    try:
        with _workspace(repo_root, workdir, stderr_stream) as root_dir:
            child_tmp = root_dir / "tmp"
            child_tmp.mkdir()
            session = _Session(effective_cfg, junit_path, child_tmp, runs, stderr_stream)
            verdict = _verify(session, repo_root, root_dir, plan, merge_base, head_sha)
    except _Inconclusive as exc:
        verdict = ("INCONCLUSIVE", exc.reason, exc.evidence)
    except (GitError, OSError) as exc:
        _emit_tail(stderr_stream, "worktree", str(exc))
        verdict = (
            "INCONCLUSIVE",
            "worktree_error",
            "the detached worktrees could not be prepared or inspected",
        )
    return result(*verdict)
