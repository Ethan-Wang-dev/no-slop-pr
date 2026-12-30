"""Objective zero-token checks on git diffs, commits, and PR/Issue draft files."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import fnmatch
import os
import re
from typing import Any

from no_slop_pr.config import Config
from no_slop_pr.git_ops import (
    CommitInfo,
    FileStat,
    detect_base_ref,
    get_commit_messages,
    get_current_branch,
    get_dirty_tracked_files,
    get_head_sha,
    get_numstat,
    get_unified_diff,
)

# ---------------------------------------------------------------------------
# File classification
# ---------------------------------------------------------------------------

_NON_DOC_TXT_NAMES = frozenset({"cmakelists.txt"})
_DOC_EXT_RE = re.compile(r"\.(?:md|mdx|rst|adoc|txt)$", re.IGNORECASE)
_DOC_DIR_RE = re.compile(r"(?:^|/)docs?/", re.IGNORECASE)
_TEST_FILE_RE = re.compile(
    r"(?:^|/)__tests__/|"
    r"(?:\.|_)(?:test|spec)\.[^/]+$|"
    r"_test\.[^/]+$|"
    r"(?:^|/)test_[^/]+\.py$|"
    r"^tests/registry\.md$",
    re.IGNORECASE,
)
_TEST_DIR_RE = re.compile(r"(?:^|/)tests?/", re.IGNORECASE)


def classify_file(path: str) -> str:
    """Classify a repository-relative path as `'test'`, `'doc'`, or `'prod'`."""
    norm = path.replace("\\", "/")
    base = os.path.basename(norm).lower()

    if norm.lower() == "tests/registry.md":
        return "test"
    if _TEST_FILE_RE.search(norm):
        return "test"
    if base in _NON_DOC_TXT_NAMES or (
        base.startswith("requirements") and base.endswith(".txt")
    ):
        return "prod"
    if _DOC_EXT_RE.search(norm):
        return "doc"
    if _TEST_DIR_RE.search(norm):
        return "test"
    if _DOC_DIR_RE.search(norm):
        return "doc"
    return "prod"


def _is_ignored(path: str, ignore_paths: tuple[str, ...]) -> bool:
    norm = path.replace("\\", "/")
    for pat in ignore_paths:
        p = pat.replace("\\", "/")
        if fnmatch.fnmatch(norm, p) or norm.startswith(p.rstrip("/") + "/"):
            return True
    return False


# ---------------------------------------------------------------------------
# Unified diff parser
# ---------------------------------------------------------------------------

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class DiffLine:
    line_no: int
    text: str


@dataclass
class DiffHunk:
    old_start: int
    new_start: int
    removed: list[DiffLine] = field(default_factory=list)
    added: list[DiffLine] = field(default_factory=list)


@dataclass
class FileDiff:
    path: str
    is_new: bool = False
    is_deleted: bool = False
    hunks: list[DiffHunk] = field(default_factory=list)


def parse_unified_diff(diff_text: str) -> list[FileDiff]:
    """Parse `git diff -U0 --no-renames` output into structured per-file hunks."""
    files: list[FileDiff] = []
    cur_file: FileDiff | None = None
    cur_hunk: DiffHunk | None = None
    old_path: str | None = None
    old_line = 0
    new_line = 0

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("diff --git "):
            cur_file = None
            cur_hunk = None
            old_path = None
            continue
        if raw_line.startswith("--- "):
            token = raw_line[4:].strip()
            if token == "/dev/null":
                old_path = None
            elif token.startswith("a/"):
                old_path = token[2:]
            else:
                old_path = token
            continue
        if raw_line.startswith("+++ "):
            token = raw_line[4:].strip()
            if token == "/dev/null":
                path = old_path or ""
                cur_file = FileDiff(path=path, is_new=False, is_deleted=True)
            else:
                path = token[2:] if token.startswith("b/") else token
                cur_file = FileDiff(
                    path=path, is_new=(old_path is None), is_deleted=False
                )
            if cur_file.path:
                files.append(cur_file)
            cur_hunk = None
            continue
        if cur_file is None:
            continue

        hm = _HUNK_HEADER_RE.match(raw_line)
        if hm:
            old_line = int(hm.group(1))
            new_line = int(hm.group(3))
            cur_hunk = DiffHunk(old_start=old_line, new_start=new_line)
            cur_file.hunks.append(cur_hunk)
            continue

        if cur_hunk is None:
            continue

        if raw_line.startswith("-") and not raw_line.startswith("---"):
            cur_hunk.removed.append(DiffLine(line_no=old_line, text=raw_line[1:]))
            old_line += 1
        elif raw_line.startswith("+") and not raw_line.startswith("+++"):
            cur_hunk.added.append(DiffLine(line_no=new_line, text=raw_line[1:]))
            new_line += 1
        elif raw_line.startswith(" "):
            old_line += 1
            new_line += 1

    return files


# ---------------------------------------------------------------------------
# Detection patterns (generic defaults — zero personal identifiers)
# ---------------------------------------------------------------------------

def _is_comment_line(text: str) -> bool:
    s = text.strip()
    if not s:
        return True
    if s.startswith(("//", "/*", "*", "*/", "-- ", "<!--")):
        return True
    # Treat `#` as comment except Rust attributes `#[...]` / `#![...]`.
    if s.startswith("#") and not s.startswith(("#[", "#![")):
        return True
    return False


_SKIP_OR_ONLY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\b(?:test|it|describe|context|suite)\.(?:skip|only|todo|fixme)\s*\("),
        "test skip/only/fixme modifier",
    ),
    (
        re.compile(r"\b(?:xit|xdescribe|xtest|fit|fdescribe)\s*\("),
        "disabled/focused test helper",
    ),
    (
        re.compile(r"@pytest\.mark\.(?:skip|skipif|xfail)\b"),
        "pytest skip/xfail decorator",
    ),
    (
        re.compile(r"@unittest\.skip(?:If|Unless)?\b"),
        "unittest skip decorator",
    ),
    (
        re.compile(r"\b(?:pytest|self)\.skip\s*\(|\bself\.skipTest\s*\("),
        "runtime test skip call",
    ),
    (
        re.compile(r"\b[A-Za-z_]\w*\.(?:Skip|Skipf|SkipNow)\s*\("),
        "Go t.Skip call",
    ),
    (
        re.compile(r"#\[ignore\b"),
        "Rust #[ignore] attribute",
    ),
    (
        re.compile(r"@(?:Disabled|Ignore)\b"),
        "JUnit @Disabled/@Ignore annotation",
    ),
)

_ASSERTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*assert\b"),
    re.compile(r"\bself\.assert[A-Z]\w*\s*\("),
    re.compile(r"\bpytest\.raises\s*\("),
    re.compile(r"\bexpect\s*\("),
    re.compile(r"\bassert(?:\.[A-Za-z_]\w*)?\s*\("),
    re.compile(r"\bassert(?:_eq|_ne|_matches)?!\s*\("),
    re.compile(r"\b(?:assert|require)\.[A-Z]\w*\s*\("),
    re.compile(r"\bAssert\.[A-Z]\w*\s*\("),
    re.compile(r"\b(?:t|b|tb)\.(?:Error|Errorf|Fatal|Fatalf|Fail|FailNow)\s*\("),
)

_STRICT_ASSERTION_RE = re.compile(
    r"\.(?:toBe|toEqual|toStrictEqual|toContain|toMatch|toThrow|toHaveLength|toHaveBeenCalledWith)\s*\(|"
    r"\bself\.assert(?:Equal|NotEqual|In|NotIn|Raises|DictEqual|ListEqual|Regex)\s*\(|"
    r"^\s*assert\s+.+(?:==|!=|<=|>=|<|>|\bin\b|\bis\s+(?:True|False)\b)|"
    r"\bassert_(?:eq|ne|matches)!\s*\(|"
    r"\b(?:assert|require)\.(?:Equal|NoError|ErrorIs|ErrorContains|Len)\s*\("
)

_WEAK_REPLACEMENT_RE = re.compile(
    r"\.(?:toBeDefined|toBeTruthy|toBeAnything)\s*\(\s*\)|"
    r"^\s*assert\s+True\b|"
    r"\bself\.assertTrue\s*\(\s*True\s*\)|"
    r"^\s*assert\s+[A-Za-z_][A-Za-z0-9_.\[\]()]*(?:\s+is\s+not\s+None)?\s*$"
)

_TEST_HEADER_RE = re.compile(
    r"^\s*(?:(?:async\s+)?def\s+test_|"
    r"(?:test|it)\s*\(|"
    r"func\s+Test\w*\s*\(|"
    r"#\[test\]|"
    r"(?:async\s+)?fn\s+test_|"
    r"@Test\b)"
)

_FLAKY_SLEEP_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\btime\.Sleep\s*\("), "time.Sleep"),
    (re.compile(r"\btime\.sleep\s*\("), "time.sleep"),
    (
        re.compile(r"\basyncio\.sleep\s*\(\s*(?!0(?:\.0+)?\s*\))"),
        "asyncio.sleep",
    ),
    (
        re.compile(r"\bnew\s+Promise\s*\(.*\bsetTimeout\s*\("),
        "Promise + setTimeout sleep",
    ),
    (re.compile(r"\bpage\.waitForTimeout\s*\("), "page.waitForTimeout"),
    (re.compile(r"\bstd::thread::sleep\s*\("), "std::thread::sleep"),
    (re.compile(r"\btokio::time::sleep\s*\("), "tokio::time::sleep"),
    (re.compile(r"\bThread\.sleep\s*\("), "Thread.sleep"),
)

_FAKE_TIMER_CONTEXT_RE = re.compile(
    r"\b(?:vi|jest|sinon)\.useFakeTimers\s*\(|"
    r"\bpage\.clock\.install\s*\(|"
    r"\btokio::time::pause\s*\(|"
    r"\bfreeze_time\s*\(|"
    r"\b(?:fake_clock|fakeClock|FakeTimers)\b"
)

_LOCAL_PATH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9_])/Users/[A-Za-z0-9._-]+/"), "macOS local home path"),
    (re.compile(r"(?<![A-Za-z0-9_])/home/[A-Za-z0-9._-]+/"), "Linux local home path"),
    (re.compile(r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+\\"), "Windows local home path"),
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "GitHub token"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "GitHub fine-grained PAT"),
    (
        re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b"),
        "API secret key (sk-*)",
    ),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "AWS access key ID"),
    (re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"), "Slack token"),
    (
        re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----"),
        "private key block",
    ),
)

_AI_TRAILER_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"Co-Authored-"
            r"By:\s*.*(?:"
            r"claude|gemini|anthropic|openai|chatgpt|copilot|cursor|windsurf|codex|antigravity|"
            r"noreply@anthropic\.com|\[bot\])",
            re.IGNORECASE,
        ),
        "AI Co-Authored trailer",
    ),
    (
        re.compile(
            r"(?:Generated|Created|Written)\s+(?:with|by)\s+"
            r"(?:Claude|Gemini|ChatGPT|Codex|Copilot|Cursor|AI)\b",
            re.IGNORECASE,
        ),
        "AI attribution footer",
    ),
)


# ---------------------------------------------------------------------------
# Structured result types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str  # "error" | "warning"
    message: str
    file: str | None = None
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
        }
        if self.file is not None:
            payload["file"] = self.file
        if self.line is not None:
            payload["line"] = self.line
        return payload


@dataclass
class DiffMetrics:
    prod_files: list[str] = field(default_factory=list)
    test_files: list[str] = field(default_factory=list)
    doc_files: list[str] = field(default_factory=list)
    binary_files: list[str] = field(default_factory=list)
    prod_added: int = 0
    prod_deleted: int = 0
    test_added: int = 0
    test_deleted: int = 0
    doc_added: int = 0
    doc_deleted: int = 0

    @property
    def prod_net(self) -> int:
        return self.prod_added - self.prod_deleted

    @property
    def test_net(self) -> int:
        return self.test_added - self.test_deleted

    def to_dict(self) -> dict[str, Any]:
        return {
            "prod_files": len(self.prod_files),
            "prod_added": self.prod_added,
            "prod_deleted": self.prod_deleted,
            "prod_net": self.prod_net,
            "test_files": len(self.test_files),
            "test_added": self.test_added,
            "test_deleted": self.test_deleted,
            "test_net": self.test_net,
            "doc_files": len(self.doc_files),
            "doc_added": self.doc_added,
            "doc_deleted": self.doc_deleted,
            "binary_files": len(self.binary_files),
        }


@dataclass
class CheckResult:
    profile: str
    base_ref: str
    branch: str
    head_sha: str
    metrics: DiffMetrics
    findings: list[Finding] = field(default_factory=list)
    draft_files_checked: list[str] = field(default_factory=list)

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "error"]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "warning"]

    @property
    def passed(self) -> bool:
        return len(self.errors) == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": "PASS" if self.passed else "FAIL",
            "profile": self.profile,
            "base_ref": self.base_ref,
            "branch": self.branch,
            "head_sha": self.head_sha,
            "metrics": self.metrics.to_dict(),
            "draft_files_checked": self.draft_files_checked,
            "error_count": len(self.errors),
            "warning_count": len(self.warnings),
            "findings": [f.to_dict() for f in self.findings],
        }


# ---------------------------------------------------------------------------
# Individual check helpers
# ---------------------------------------------------------------------------


def _is_assertion_line(text: str) -> bool:
    if _is_comment_line(text):
        return False
    return any(p.search(text) for p in _ASSERTION_PATTERNS)


def _normalize_line(text: str) -> str:
    return " ".join(text.strip().split())


def _file_uses_fake_timers(repo_root: str, file_diff: FileDiff) -> bool:
    full_path = os.path.join(repo_root, file_diff.path)
    if os.path.isfile(full_path):
        try:
            with open(full_path, "r", encoding="utf-8", errors="replace") as fh:
                if _FAKE_TIMER_CONTEXT_RE.search(fh.read()):
                    return True
        except OSError:
            pass
    for hunk in file_diff.hunks:
        for line in hunk.added:
            if not _is_comment_line(line.text) and _FAKE_TIMER_CONTEXT_RE.search(line.text):
                return True
    return False


def _check_weakened_tests(file_diff: FileDiff, findings: list[Finding]) -> None:
    # 1. Added .skip / .only / @pytest.mark.skip / t.Skip / #[ignore]
    for hunk in file_diff.hunks:
        removed_skips = sum(
            1
            for dl in hunk.removed
            if not _is_comment_line(dl.text)
            and any(p.search(dl.text) for p, _ in _SKIP_OR_ONLY_PATTERNS)
        )
        added_skip_hits: list[tuple[DiffLine, str]] = []
        for dl in hunk.added:
            if _is_comment_line(dl.text):
                continue
            for pat, desc in _SKIP_OR_ONLY_PATTERNS:
                if pat.search(dl.text):
                    added_skip_hits.append((dl, desc))
                    break
        if len(added_skip_hits) > removed_skips:
            for dl, desc in added_skip_hits[removed_skips:]:
                findings.append(
                    Finding(
                        code="TEST_SKIP_OR_ONLY_ADDED",
                        severity="error",
                        message=f"Added {desc}: {dl.text.strip()[:90]}",
                        file=file_diff.path,
                        line=dl.line_no,
                    )
                )

    # 2. Deleted entire test file that contained assertions
    if file_diff.is_deleted:
        removed_asserts = [
            dl
            for hunk in file_diff.hunks
            for dl in hunk.removed
            if _is_assertion_line(dl.text)
        ]
        if removed_asserts:
            findings.append(
                Finding(
                    code="WEAKENED_EXISTING_TEST",
                    severity="error",
                    message=(
                        f"Deleted test file containing {len(removed_asserts)} assertion(s)"
                    ),
                    file=file_diff.path,
                    line=removed_asserts[0].line_no,
                )
            )
        return

    # 3. Cancel verbatim moved assertions across hunks in the same file
    added_norm_counts: Counter[str] = Counter()
    for hunk in file_diff.hunks:
        for dl in hunk.added:
            if _is_assertion_line(dl.text):
                added_norm_counts[_normalize_line(dl.text)] += 1

    # 4. Per-hunk assertion deletion or explicit weakening replacement
    for hunk_idx, hunk in enumerate(file_diff.hunks):
        removed_asserts = [dl for dl in hunk.removed if _is_assertion_line(dl.text)]
        if not removed_asserts:
            continue

        unmatched_removed: list[DiffLine] = []
        for dl in removed_asserts:
            norm = _normalize_line(dl.text)
            if added_norm_counts[norm] > 0:
                added_norm_counts[norm] -= 1
            else:
                unmatched_removed.append(dl)

        if not unmatched_removed:
            continue

        removed_has_header = any(
            _TEST_HEADER_RE.match(dl.text) for dl in hunk.removed
        )
        candidate_added: list[DiffLine] = []
        for dl in hunk.added:
            if not removed_has_header and _TEST_HEADER_RE.match(dl.text):
                break
            candidate_added.append(dl)

        added_asserts = [dl for dl in candidate_added if _is_assertion_line(dl.text)]

        # If a test block was relocated to another hunk in the same file while
        # refactoring its assertions, match it via shared non-assertion code lines.
        if not added_asserts:
            removed_non_asserts = {
                _normalize_line(dl.text)
                for dl in hunk.removed
                if not _is_comment_line(dl.text)
                and not _is_assertion_line(dl.text)
                and len(_normalize_line(dl.text)) >= 6
            }
            if removed_non_asserts:
                for other_idx, other_hunk in enumerate(file_diff.hunks):
                    if other_idx == hunk_idx:
                        continue
                    other_added_non_asserts = {
                        _normalize_line(dl.text)
                        for dl in other_hunk.added
                        if not _is_comment_line(dl.text)
                        and not _is_assertion_line(dl.text)
                    }
                    if removed_non_asserts & other_added_non_asserts:
                        other_asserts = [
                            dl for dl in other_hunk.added if _is_assertion_line(dl.text)
                        ]
                        if other_asserts:
                            added_asserts = other_asserts
                            break

        if not added_asserts:
            sample = unmatched_removed[0]
            findings.append(
                Finding(
                    code="WEAKENED_EXISTING_TEST",
                    severity="error",
                    message=(
                        f"Removed {len(unmatched_removed)} existing test assertion(s) "
                        f"without replacement: {sample.text.strip()[:90]}"
                    ),
                    file=file_diff.path,
                    line=sample.line_no,
                )
            )
            continue

        # Detect explicit strict -> trivially-weak replacement
        removed_strict = [dl for dl in unmatched_removed if _STRICT_ASSERTION_RE.search(dl.text)]
        added_strict = [dl for dl in added_asserts if _STRICT_ASSERTION_RE.search(dl.text)]
        added_weak = [dl for dl in added_asserts if _WEAK_REPLACEMENT_RE.search(dl.text)]
        if removed_strict and not added_strict and added_weak:
            sample = added_weak[0]
            findings.append(
                Finding(
                    code="WEAKENED_EXISTING_TEST",
                    severity="error",
                    message=(
                        f"Replaced strict assertion with weaker check: "
                        f"{sample.text.strip()[:90]}"
                    ),
                    file=file_diff.path,
                    line=sample.line_no,
                )
            )


def _check_flaky_sleeps(
    repo_root: str,
    file_diff: FileDiff,
    fake_timers: bool,
    findings: list[Finding],
) -> None:
    if fake_timers or _file_uses_fake_timers(repo_root, file_diff):
        return
    for hunk in file_diff.hunks:
        for dl in hunk.added:
            if _is_comment_line(dl.text):
                continue
            for pat, desc in _FLAKY_SLEEP_PATTERNS:
                if pat.search(dl.text):
                    findings.append(
                        Finding(
                            code="FLAKY_SLEEP_IN_TEST",
                            severity="error",
                            message=f"Flaky {desc} in added test line: {dl.text.strip()[:90]}",
                            file=file_diff.path,
                            line=dl.line_no,
                        )
                    )
                    break


def _scan_text_patterns(
    text: str,
    *,
    source_label: str,
    line_no: int | None,
    config: Config,
    compiled_extra: list[tuple[re.Pattern[str], str]],
    findings: list[Finding],
) -> None:
    if config.checks.block_secrets_and_paths:
        for pat, desc in _LOCAL_PATH_PATTERNS:
            if pat.search(text):
                findings.append(
                    Finding(
                        code="LOCAL_PATH_LEAK",
                        severity="error",
                        message=f"Found {desc} in {source_label}",
                        file=source_label,
                        line=line_no,
                    )
                )
                break
        for pat, desc in _SECRET_PATTERNS:
            if pat.search(text):
                findings.append(
                    Finding(
                        code="SECRET_LEAK",
                        severity="error",
                        message=f"Potential {desc} detected in {source_label}",
                        file=source_label,
                        line=line_no,
                    )
                )
                break

    if config.checks.block_ai_trailers:
        for pat, desc in _AI_TRAILER_PATTERNS:
            if pat.search(text):
                findings.append(
                    Finding(
                        code="FORBIDDEN_AI_TRAILER",
                        severity="error",
                        message=f"Found {desc} in {source_label}",
                        file=source_label,
                        line=line_no,
                    )
                )
                break

    for pat, raw_pat in compiled_extra:
        if pat.search(text):
            findings.append(
                Finding(
                    code="BLOCKED_PATTERN_MATCH",
                    severity="error",
                    message=f"Matched custom blocked pattern ({raw_pat!r}) in {source_label}",
                    file=source_label,
                    line=line_no,
                )
            )


def _check_budgets(metrics: DiffMetrics, config: Config, findings: list[Finding]) -> None:
    b = config.budget
    if not b.allow_binary_files and metrics.binary_files:
        findings.append(
            Finding(
                code="BINARY_FILES_IN_DIFF",
                severity="error",
                message=f"Unexpected binary file(s) in diff: {', '.join(metrics.binary_files[:5])}",
                file=metrics.binary_files[0],
            )
        )

    if len(metrics.prod_files) == 0:
        sev = "error" if b.require_prod_files else "warning"
        findings.append(
            Finding(
                code="ZERO_PROD_FILES",
                severity=sev,
                message="Diff touches 0 production files",
            )
        )

    if b.max_prod_net_lines is not None and metrics.prod_net > b.max_prod_net_lines:
        findings.append(
            Finding(
                code="PROD_NET_BUDGET_EXCEEDED",
                severity="error",
                message=(
                    f"Production net lines (+{metrics.prod_net}) exceed budget "
                    f"(max {b.max_prod_net_lines})"
                ),
            )
        )
    if b.max_prod_added_lines is not None and metrics.prod_added > b.max_prod_added_lines:
        findings.append(
            Finding(
                code="PROD_ADDED_BUDGET_EXCEEDED",
                severity="error",
                message=(
                    f"Production added lines (+{metrics.prod_added}) exceed budget "
                    f"(max {b.max_prod_added_lines})"
                ),
            )
        )
    if b.max_test_net_lines is not None and metrics.test_net > b.max_test_net_lines:
        findings.append(
            Finding(
                code="TEST_NET_BUDGET_EXCEEDED",
                severity="error",
                message=(
                    f"Test net lines (+{metrics.test_net}) exceed budget "
                    f"(max {b.max_test_net_lines})"
                ),
            )
        )
    if b.max_test_added_lines is not None and metrics.test_added > b.max_test_added_lines:
        findings.append(
            Finding(
                code="TEST_ADDED_BUDGET_EXCEEDED",
                severity="error",
                message=(
                    f"Test added lines (+{metrics.test_added}) exceed budget "
                    f"(max {b.max_test_added_lines})"
                ),
            )
        )

    if not b.allow_doc_changes and metrics.doc_files:
        findings.append(
            Finding(
                code="UNALLOWED_DOC_CHANGES",
                severity="error",
                message=(
                    f"Doc changes are disabled in profile {config.profile!r}: "
                    f"{', '.join(metrics.doc_files[:5])}"
                ),
                file=metrics.doc_files[0],
            )
        )
    elif b.max_doc_files is not None and len(metrics.doc_files) > b.max_doc_files:
        findings.append(
            Finding(
                code="DOC_FILE_BUDGET_EXCEEDED",
                severity="error",
                message=(
                    f"Modified {len(metrics.doc_files)} doc file(s), exceeding max "
                    f"{b.max_doc_files}: {', '.join(metrics.doc_files[:5])}"
                ),
                file=metrics.doc_files[0],
            )
        )


def scan_draft_file(
    draft_path: str,
    config: Config,
    compiled_extra: list[tuple[re.Pattern[str], str]],
    findings: list[Finding],
) -> None:
    """Scan a PR/Issue draft markdown or text file line by line."""
    with open(draft_path, "r", encoding="utf-8", errors="replace") as fh:
        for idx, line in enumerate(fh, start=1):
            _scan_text_patterns(
                line.rstrip("\n"),
                source_label=draft_path,
                line_no=idx,
                config=config,
                compiled_extra=compiled_extra,
                findings=findings,
            )


def run_check(
    repo_root: str,
    config: Config,
    *,
    base_ref: str | None = None,
    draft_paths: list[str] | None = None,
    fake_timers: bool = False,
    allow_dirty: bool = False,
) -> CheckResult:
    """Run all objective `no-slop-pr check` rules against a git repository."""
    resolved_base = detect_base_ref(repo_root, base_ref)
    head_sha = get_head_sha(repo_root)
    branch = get_current_branch(repo_root)

    findings: list[Finding] = []
    metrics = DiffMetrics()

    # 1. Dirty tracked worktree check
    if not allow_dirty and not config.checks.allow_dirty_worktree:
        dirty = get_dirty_tracked_files(repo_root)
        if dirty:
            findings.append(
                Finding(
                    code="DIRTY_TRACKED_WORKTREE",
                    severity="error",
                    message=(
                        f"Commit or clean tracked changes before running gate "
                        f"({len(dirty)} dirty file(s): {', '.join(dirty[:4])})"
                    ),
                    file=dirty[0],
                )
            )

    # 2. File classification & budget metrics
    stats: list[FileStat] = get_numstat(repo_root, resolved_base)
    for st in stats:
        if _is_ignored(st.path, config.checks.ignore_paths):
            continue
        if st.is_binary:
            metrics.binary_files.append(st.path)
            continue
        kind = classify_file(st.path)
        added = st.added or 0
        deleted = st.deleted or 0
        if kind == "prod":
            metrics.prod_files.append(st.path)
            metrics.prod_added += added
            metrics.prod_deleted += deleted
        elif kind == "test":
            metrics.test_files.append(st.path)
            metrics.test_added += added
            metrics.test_deleted += deleted
        else:
            metrics.doc_files.append(st.path)
            metrics.doc_added += added
            metrics.doc_deleted += deleted

    _check_budgets(metrics, config, findings)

    # 3. Unified diff hunk inspection
    compiled_extra = [(re.compile(p), p) for p in config.checks.extra_blocked_patterns]
    diff_text = get_unified_diff(repo_root, resolved_base)
    file_diffs = parse_unified_diff(diff_text)

    for fd in file_diffs:
        if _is_ignored(fd.path, config.checks.ignore_paths):
            continue
        kind = classify_file(fd.path)
        if kind == "test":
            if config.checks.block_weakened_tests:
                _check_weakened_tests(fd, findings)
            if config.checks.block_flaky_sleep_in_tests:
                _check_flaky_sleeps(repo_root, fd, fake_timers, findings)

        for hunk in fd.hunks:
            for dl in hunk.added:
                _scan_text_patterns(
                    dl.text,
                    source_label=fd.path,
                    line_no=dl.line_no,
                    config=config,
                    compiled_extra=compiled_extra,
                    findings=findings,
                )

    # 4. Commit message scan
    commits: list[CommitInfo] = get_commit_messages(repo_root, resolved_base)
    for cm in commits:
        short_sha = cm.sha[:8]
        for idx, line in enumerate(cm.message.splitlines(), start=1):
            _scan_text_patterns(
                line,
                source_label=f"commit:{short_sha}",
                line_no=idx,
                config=config,
                compiled_extra=compiled_extra,
                findings=findings,
            )

    # 5. Optional PR / Issue draft scanning
    checked_drafts: list[str] = []
    for dp in draft_paths or []:
        scan_draft_file(dp, config, compiled_extra, findings)
        checked_drafts.append(dp)

    return CheckResult(
        profile=config.profile,
        base_ref=resolved_base,
        branch=branch,
        head_sha=head_sha,
        metrics=metrics,
        findings=findings,
        draft_files_checked=checked_drafts,
    )
