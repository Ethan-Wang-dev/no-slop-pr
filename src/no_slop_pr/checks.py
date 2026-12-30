"""Objective zero-token checks on git diffs, commits, and PR/Issue draft files."""

from __future__ import annotations

import ast
from collections import Counter
from dataclasses import asdict, dataclass, field
import fnmatch
import os
import re
from typing import Any

from no_slop_pr.config import DEFAULT_CONFIG_FILENAME, Config, ConfigError
from no_slop_pr.git_ops import (
    detect_base_ref,
    get_commit_messages,
    get_dirty_tracked_files,
    get_numstat,
    get_unified_diff,
    read_file_at_ref,
    resolve_head_ref,
)

# ---------------------------------------------------------------------------
# File classification (excludes lockfiles & CI workflows from prod line budget)
# ---------------------------------------------------------------------------

_LOCKFILES = frozenset(
    {
        "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "uv.lock", "cargo.lock",
        "go.sum", "poetry.lock", "gemfile.lock", "composer.lock", "bun.lock", "bun.lockb",
    }
)
_CI_WORKFLOW_RE = re.compile(r"^\.github/workflows/[^/]+\.ya?ml$", re.IGNORECASE)
_DOC_EXT_RE = re.compile(r"\.(?:md|mdx|rst|adoc|txt)$", re.IGNORECASE)
_DOC_DIR_RE = re.compile(r"(?:^|/)docs?/", re.IGNORECASE)
_TEST_FILE_RE = re.compile(r"(?:^|/)__tests__/|(?:\.|_)(?:test|spec)\.[^/.]+$|_test\.[^/.]+$|(?:^|/)test_[^/]+\.py$", re.IGNORECASE)
_TEST_DIR_RE = re.compile(r"(?:^|/)tests?/", re.IGNORECASE)


def classify_file(path: str) -> str:
    """Classify a path as `'test'`, `'doc'`, `'meta'` (lockfiles/CI), or `'prod'`."""
    norm = path.replace("\\", "/")
    base = os.path.basename(norm).lower()
    if base in _LOCKFILES or _CI_WORKFLOW_RE.match(norm):
        return "meta"
    if _TEST_FILE_RE.search(norm):
        return "test"
    if base == "cmakelists.txt" or (base.startswith("requirements") and base.endswith(".txt")):
        return "prod"
    if _DOC_EXT_RE.search(norm):
        return "doc"
    if _TEST_DIR_RE.search(norm):
        return "test"
    return "doc" if _DOC_DIR_RE.search(norm) else "prod"


def _is_ignored(path: str, ignore_paths: tuple[str, ...]) -> bool:
    norm = path.replace("\\", "/")
    return any(
        fnmatch.fnmatch(norm, p.replace("\\", "/")) or norm.startswith(p.replace("\\", "/").rstrip("/") + "/")
        for p in ignore_paths
    )


# ---------------------------------------------------------------------------
# Hunk-count-aware unified diff parser (immune to `+++ x` content spoofing)
# ---------------------------------------------------------------------------

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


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
    files: list[FileDiff] = []
    cur_file: FileDiff | None = None
    cur_hunk: DiffHunk | None = None
    old_path: str | None = None
    old_line = new_line = old_rem = new_rem = 0

    for raw in diff_text.splitlines():
        if cur_hunk is not None and (old_rem > 0 or new_rem > 0):
            if raw.startswith("\\"):
                continue
            if raw.startswith("-"):
                cur_hunk.removed.append(DiffLine(old_line, raw[1:]))
                old_line, old_rem = old_line + 1, old_rem - 1
                continue
            if raw.startswith("+"):
                cur_hunk.added.append(DiffLine(new_line, raw[1:]))
                new_line, new_rem = new_line + 1, new_rem - 1
                continue
            if raw.startswith(" "):
                old_line, new_line, old_rem, new_rem = old_line + 1, new_line + 1, old_rem - 1, new_rem - 1
                continue
            old_rem = new_rem = 0

        if raw.startswith("diff --git "):
            cur_file = cur_hunk = old_path = None
        elif raw.startswith("--- "):
            tok = raw[4:].strip()
            old_path = None if tok == "/dev/null" else (tok[2:] if tok.startswith("a/") else tok)
        elif raw.startswith("+++ "):
            tok = raw[4:].strip()
            if tok == "/dev/null":
                cur_file = FileDiff(old_path or "", is_new=False, is_deleted=True)
            else:
                cur_file = FileDiff(tok[2:] if tok.startswith("b/") else tok, is_new=(old_path is None))
            if cur_file.path:
                files.append(cur_file)
            cur_hunk = None
        elif cur_file is not None and (hm := _HUNK_RE.match(raw)):
            old_line = int(hm.group(1))
            old_rem = int(hm.group(2)) if hm.group(2) is not None else 1
            new_line = int(hm.group(3))
            new_rem = int(hm.group(4)) if hm.group(4) is not None else 1
            cur_hunk = DiffHunk(old_line, new_line)
            cur_file.hunks.append(cur_hunk)
    return files


# ---------------------------------------------------------------------------
# Detection patterns (generic defaults — zero personal identifiers)
# ---------------------------------------------------------------------------


def _is_comment(text: str) -> bool:
    s = text.strip()
    return not s or s.startswith(("//", "/*", "*", "*/", "-- ", "<!--")) or (s.startswith("#") and not s.startswith(("#[", "#![")))


_SKIP_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:test|it|describe|context|suite)\.(?:skip|only|todo|fixme)\s*\("), "test skip/only/fixme modifier"),
    (re.compile(r"\b(?:xit|xdescribe|xtest|fit|fdescribe)\s*\("), "disabled/focused test helper"),
    (re.compile(r"@pytest\.mark\.(?:skip|skipif|xfail)\b|@unittest\.skip(?:If|Unless)?\b"), "Python skip/xfail decorator"),
    (re.compile(r"\b(?:pytest|self)\.skip\s*\(|\bself\.skipTest\s*\("), "runtime test skip call"),
    (re.compile(r"\b[A-Za-z_]\w*\.(?:Skip|Skipf|SkipNow)\s*\("), "Go t.Skip call"),
    (re.compile(r"#\[ignore\b|@(?:Disabled|Ignore)\b"), "test ignore/disabled attribute"),
)
# Playwright runtime form `test.skip(<condition>, 'reason')` (also it./fixme), whole call on one line.
# The condition must not be a literal (string/template = test title, true/1/!0/null...) nor contain
# another statement or a function block body; literal operands of ||/&&/??/=> also disqualify it.
_CONDITIONAL_SKIP_RE = re.compile(
    r"^\s*(?:test|it)\.(?:skip|fixme)\s*\((?P<cond>.+?),\s*(?:'[^'\\]*'|\"[^\"\\]*\"|`[^`\\]*`)\s*\)\s*;?\s*$"
)
_LITERAL_OPERAND_RE = re.compile(
    r"^[\s!()]*(?:['\"`].*|true|false|null|undefined|NaN|Infinity|-?\d[\w.]*|\[\s*\]|\{\s*\})[\s()]*$"
)
_BAD_COND_RE = re.compile(r";|=>\s*\{|\bfunction\b|\basync\b")


def _is_conditional_skip(text: str) -> bool:
    m = _CONDITIONAL_SKIP_RE.match(text)
    if not m or _BAD_COND_RE.search(m["cond"]) or any(p.search(m["cond"]) for p, _ in _SKIP_PATTERNS):
        return False
    return not any(_LITERAL_OPERAND_RE.match(op) for op in re.split(r"\|\||&&|\?\?|=>", m["cond"]))


_ASSERT_RE = re.compile(
    r"^\s*assert\b|\bself\.assert[A-Z]\w*\s*\(|\bpytest\.raises\s*\(|\bexpect\s*\(|"
    r"\bassert(?:\.[A-Za-z_]\w*)?\s*\(|\bassert(?:_eq|_ne|_matches)?!\s*\(|"
    r"\b(?:assert|require|Assert)\.[A-Z]\w*\s*\(|\b(?:t|b|tb)\.(?:Error|Errorf|Fatal|Fatalf|Fail|FailNow)\s*\("
)
_STRICT_ASSERT_RE = re.compile(
    r"\.(?:toBe|toEqual|toStrictEqual|toContain|toMatch|toThrow|toHaveLength|toHaveBeenCalledWith)\s*\(|"
    r"\bself\.assert(?:Equal|NotEqual|In|NotIn|Raises|DictEqual|ListEqual|Regex)\s*\(|"
    r"^\s*assert\s+.+(?:==|!=|<=|>=|<|>|\bin\b|\bis\s+(?:True|False)\b)|"
    r"\bassert_(?:eq|ne|matches)!\s*\(|\b(?:assert|require)\.(?:Equal|NoError|ErrorIs|ErrorContains|Len)\s*\("
)
_WEAK_ASSERT_RE = re.compile(
    r"\.(?:toBeDefined|toBeTruthy|toBeAnything|toBeNull|toBeUndefined)\s*\(\s*\)|"
    r"\.not\.(?:toBeNull|toBeUndefined)\s*\(\s*\)|^\s*assert\s+True\b|"
    r"\bself\.assert(?:True\s*\(\s*[A-Za-z_][A-Za-z0-9_.\[\]]*\s*\)|IsNotNone\s*\(|IsNone\s*\()|"
    r"^\s*assert\s+[A-Za-z_][A-Za-z0-9_.\[\]()]*(?:\s+is\s+(?:not\s+)?None)?\s*$"
)
_SELF_CMP_RE = re.compile(
    r"\bassertEqual\s*\(\s*([^,]+?)\s*,\s*\1\s*\)|"
    r"\bexpect\s*\(\s*([^)]+?)\s*\)\s*\.to(?:Be|Equal|StrictEqual)\s*\(\s*\2\s*\)|"
    r"^\s*assert\s+(.+?)\s*==\s*\3\s*$"
)
_TEST_HEADER_RE = re.compile(r"^\s*(?:(?:async\s+)?def\s+test_|(?:test|it)\s*\(|func\s+Test\w*\s*\(|#\[test\]|(?:async\s+)?fn\s+test_|@Test\b)")
_IF_GUARD_RE = re.compile(r"^\s*if\b")

_SLEEP_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\btime\.Sleep\s*\(|\btime\.sleep\s*\("), "blocking sleep"),
    (re.compile(r"\basyncio\.sleep\s*\(\s*(?!0(?:\.0+)?\s*\))"), "asyncio.sleep"),
    (re.compile(r"\bnew\s+Promise\s*\(.*\bsetTimeout\s*\("), "Promise + setTimeout sleep"),
    (re.compile(r"\bpage\.waitForTimeout\s*\("), "page.waitForTimeout"),
    (re.compile(r"\b(?:std::thread|tokio::time|Thread)\.sleep\s*\("), "thread/async sleep"),
)
_FAKE_TIMER_RE = re.compile(
    r"\b(?:vi|jest|sinon)\.useFakeTimers\s*\(|\bpage\.clock\.install\s*\(|"
    r"\btokio::time::pause\s*\(|\bfreeze_time\s*\(|\b(?:fake_clock|fakeClock|FakeTimers)\b"
)
_LOCAL_PATH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9_])/Users/[A-Za-z0-9._-]+/"), "macOS local home path"),
    (re.compile(r"(?<![A-Za-z0-9_])/home/(?!node/|runner/|vscode/|app/)[A-Za-z0-9._-]+/"), "Linux local home path"),
    (re.compile(r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+\\"), "Windows local home path"),
)
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "GitHub token"),
    (re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b"), "API secret key (sk-*)"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "AWS access key ID"),
    (re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"), "Slack token"),
    (re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----"), "private key block"),
)
_AI_TRAILER_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"Co-Authored-" r"By:\s*.*(?:"
            r"claude|gemini|anthropic|openai|chatgpt|copilot|cursor|windsurf|codex|antigravity|"
            r"devin|aider|noreply@anthropic\.com)",
            re.IGNORECASE,
        ),
        "AI Co-Authored trailer",
    ),
    (
        re.compile(
            r"(?:Generated|Created|Written)\s+(?:with|by)\s+" r"(?:Claude|Gemini|ChatGPT|Codex|Copilot|AI)\b|"
            r"(?:Generated|Created|Written)\s+with\s+" r"Cursor\b",
            re.IGNORECASE,
        ),
        "AI attribution footer",
    ),
)


# ---------------------------------------------------------------------------
# Shared result types & compact finding helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str
    message: str
    file: str | None = None
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"code": self.code, "severity": self.severity, "message": self.message}
        if self.file is not None:
            d["file"] = self.file
        if self.line is not None:
            d["line"] = self.line
        return d


def err(findings: list[Finding], code: str, message: str, file: str | None = None, line: int | None = None) -> None:
    findings.append(Finding(code, "error", message, file, line))


def warn(findings: list[Finding], code: str, message: str, file: str | None = None, line: int | None = None) -> None:
    findings.append(Finding(code, "warning", message, file, line))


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
        raw = asdict(self)
        return {**{k: len(v) if isinstance(v, list) else v for k, v in raw.items()}, "prod_net": self.prod_net, "test_net": self.test_net}


@dataclass
class GateResult:
    profile: str
    branch: str
    head_sha: str
    findings: list[Finding] = field(default_factory=list)

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "error"]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "warning"]

    @property
    def passed(self) -> bool:
        return not self.errors

    def _base_dict(self) -> dict[str, Any]:
        return {
            "verdict": "PASS" if self.passed else "FAIL",
            "profile": self.profile,
            "branch": self.branch,
            "head_sha": self.head_sha,
            "error_count": len(self.errors),
            "warning_count": len(self.warnings),
            "findings": [f.to_dict() for f in self.findings],
        }


@dataclass
class CheckResult(GateResult):
    base_ref: str = ""
    metrics: DiffMetrics = field(default_factory=DiffMetrics)
    draft_files_checked: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            **self._base_dict(),
            "base_ref": self.base_ref,
            "metrics": self.metrics.to_dict(),
            "draft_files_checked": self.draft_files_checked,
        }


# ---------------------------------------------------------------------------
# Individual check helpers
# ---------------------------------------------------------------------------


def _is_assertion(text: str) -> bool:
    return not _is_comment(text) and bool(_ASSERT_RE.search(text))


def _indent(text: str) -> int:
    return len(text) - len(text.lstrip(" \t"))


def _norm_indented(text: str) -> str:
    ind = _indent(text)
    return text[:ind] + " ".join(text[ind:].split())


def _file_uses_fake_timers(file_diff: FileDiff, content: str) -> bool:
    lines = content.splitlines() if content else [dl.text for h in file_diff.hunks for dl in h.added]
    return any(not _is_comment(ln) and _FAKE_TIMER_RE.search(ln) for ln in lines)


def _is_zero_sleep_arg(call: ast.Call) -> bool:
    if len(call.args) == 1 and not call.keywords:
        arg = call.args[0]
    elif not call.args and len(call.keywords) == 1 and call.keywords[0].arg == "delay":
        arg = call.keywords[0].value
    else:
        return False
    return isinstance(arg, ast.Constant) and not isinstance(arg.value, bool) and isinstance(arg.value, (int, float)) and arg.value == 0


def _scan_py_stmts_bindings(stmts: list[ast.stmt], scope: dict[str, str]) -> None:
    """Collect `time`/`asyncio` sleep imports in the current lexical scope."""
    for stmt in stmts:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                name = alias.asname or alias.name.split(".", 1)[0]
                if alias.name == "time":
                    scope[name] = "time_mod"
                elif alias.name in ("asyncio", "asyncio.tasks"):
                    scope[name] = "asyncio_mod"
        elif isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and stmt.module in ("time", "asyncio", "asyncio.tasks"):
            kind = "time_sleep" if stmt.module == "time" else "asyncio_sleep"
            for alias in stmt.names:
                if alias.name in ("sleep", "*"):
                    scope[alias.asname or "sleep"] = kind
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if stmt.name in scope:
                scope[stmt.name] = "other"
        else:
            for attr in ("body", "orelse", "finalbody"):
                sub = getattr(stmt, attr, None)
                if isinstance(sub, list) and sub and isinstance(sub[0], ast.stmt):
                    _scan_py_stmts_bindings(sub, scope)
            for handler in getattr(stmt, "handlers", ()):
                _scan_py_stmts_bindings(handler.body, scope)
            for case in getattr(stmt, "cases", ()):
                _scan_py_stmts_bindings(case.body, scope)


def _arg_names(args: ast.arguments) -> list[str]:
    names = [a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
    if args.vararg:
        names.append(args.vararg.arg)
    if args.kwarg:
        names.append(args.kwarg.arg)
    return names


def _walk_py_sleeps(node: ast.AST, scope: dict[str, str], added_lines: dict[int, str], hits: list[tuple[int, str, str]]) -> None:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
        outer = (
            (*node.decorator_list, *node.bases, *(kw.value for kw in node.keywords))
            if isinstance(node, ast.ClassDef)
            else (*(getattr(node, "decorator_list", ())), *node.args.defaults, *(d for d in node.args.kw_defaults if d is not None))
        )
        for expr in outer:
            _walk_py_sleeps(expr, scope, added_lines, hits)
        child_scope = dict(scope)
        if not isinstance(node, ast.ClassDef):
            for name in _arg_names(node.args):
                if name in child_scope:
                    child_scope[name] = "other"
        if isinstance(node.body, list):
            _scan_py_stmts_bindings(node.body, child_scope)
            for stmt in node.body:
                _walk_py_sleeps(stmt, child_scope, added_lines, hits)
        else:
            _walk_py_sleeps(node.body, child_scope, added_lines, hits)
        return

    if isinstance(node, ast.Call):
        end_ln = getattr(node, "end_lineno", None) or node.lineno
        hit_ln = node.lineno if node.lineno in added_lines else next((ln for ln in range(node.lineno, end_ln + 1) if ln in added_lines), None)
        if hit_ln is not None:
            kind: str | None = None
            if isinstance(node.func, ast.Name):
                cand = scope.get(node.func.id)
                if cand in ("time_sleep", "asyncio_sleep"):
                    kind = cand
            elif isinstance(node.func, ast.Attribute) and node.func.attr == "sleep" and isinstance(node.func.value, ast.Name):
                cand = scope.get(node.func.value.id)
                if cand in ("time_mod", "asyncio_mod"):
                    kind = cand
            if kind in ("time_mod", "time_sleep"):
                hits.append((hit_ln, "blocking sleep", added_lines[hit_ln]))
            elif kind in ("asyncio_mod", "asyncio_sleep") and not _is_zero_sleep_arg(node):
                hits.append((hit_ln, "asyncio.sleep", added_lines[hit_ln]))

    for child in ast.iter_child_nodes(node):
        _walk_py_sleeps(child, scope, added_lines, hits)


def _check_weakened_tests(file_diff: FileDiff, findings: list[Finding]) -> None:
    for hunk in file_diff.hunks:
        rem_skips = sum(1 for dl in hunk.removed if not _is_comment(dl.text) and any(p.search(dl.text) for p, _ in _SKIP_PATTERNS))
        add_hits = [
            (dl, desc, i)
            for dl in hunk.added
            if not _is_comment(dl.text)
            for i, (pat, desc) in enumerate(_SKIP_PATTERNS)
            if pat.search(dl.text)
        ]
        for dl, desc, i in add_hits[rem_skips:]:
            if i == 0 and _is_conditional_skip(dl.text):
                warn(findings, "TEST_CONDITIONAL_SKIP_ADDED", f"Added conditional skip (verify the condition): {dl.text.strip()[:90]}", file_diff.path, dl.line_no)
            else:
                err(findings, "TEST_SKIP_OR_ONLY_ADDED", f"Added {desc}: {dl.text.strip()[:90]}", file_diff.path, dl.line_no)

    if file_diff.is_deleted:
        rem = [dl for h in file_diff.hunks for dl in h.removed if _is_assertion(dl.text)]
        if rem:
            err(findings, "WEAKENED_EXISTING_TEST", f"Deleted test file containing {len(rem)} assertion(s)", file_diff.path, rem[0].line_no)
        return

    added_norm = Counter(_norm_indented(dl.text) for h in file_diff.hunks for dl in h.added if _is_assertion(dl.text))
    for hunk in file_diff.hunks:
        rem_asserts = [dl for dl in hunk.removed if _is_assertion(dl.text)]
        if not rem_asserts:
            continue
        unmatched: list[DiffLine] = []
        for dl in rem_asserts:
            key = _norm_indented(dl.text)
            if added_norm[key] > 0:
                added_norm[key] -= 1
            else:
                unmatched.append(dl)
        if not unmatched:
            continue

        rem_has_header = any(_TEST_HEADER_RE.match(dl.text) for dl in hunk.removed)
        rem_min_ind = min(_indent(dl.text) for dl in unmatched)
        if_ind: int | None = None
        valid_repl: list[DiffLine] = []
        for dl in hunk.added:
            if not rem_has_header and _TEST_HEADER_RE.match(dl.text):
                break
            if _is_comment(dl.text):
                continue
            ind = _indent(dl.text)
            if if_ind is not None and ind <= if_ind:
                if_ind = None
            if _IF_GUARD_RE.match(dl.text) and ind <= rem_min_ind:
                if_ind = ind
                continue
            if _is_assertion(dl.text) and (if_ind is None or ind <= if_ind):
                valid_repl.append(dl)

        if not valid_repl:
            s = unmatched[0]
            err(findings, "WEAKENED_EXISTING_TEST", f"Removed or conditionally wrapped {len(unmatched)} existing assertion(s): {s.text.strip()[:90]}", file_diff.path, s.line_no)
            continue

        rem_strict = [dl for dl in unmatched if _STRICT_ASSERT_RE.search(dl.text) and not _WEAK_ASSERT_RE.search(dl.text)]
        add_strict = [dl for dl in valid_repl if _STRICT_ASSERT_RE.search(dl.text) and not _WEAK_ASSERT_RE.search(dl.text) and not _SELF_CMP_RE.search(dl.text)]
        add_weak = [dl for dl in valid_repl if _WEAK_ASSERT_RE.search(dl.text) or _SELF_CMP_RE.search(dl.text)]
        if rem_strict and not add_strict and add_weak:
            s = add_weak[0]
            err(findings, "WEAKENED_EXISTING_TEST", f"Replaced strict assertion with weaker check: {s.text.strip()[:90]}", file_diff.path, s.line_no)


def _check_flaky_sleeps(
    repo_root: str,
    file_diff: FileDiff,
    fake_timers: bool,
    findings: list[Finding],
    *,
    head_ref: str = "HEAD",
) -> None:
    content = read_file_at_ref(repo_root, head_ref, file_diff.path) or ""
    if fake_timers or _file_uses_fake_timers(file_diff, content):
        return
    if file_diff.path.lower().endswith(".py") and content:
        added_lines = {dl.line_no: dl.text for h in file_diff.hunks for dl in h.added}
        if not added_lines:
            return
        hits: list[tuple[int, str, str]] | None = []
        try:
            tree = ast.parse(content)
            mod_scope = {"time": "time_mod", "asyncio": "asyncio_mod"}
            _scan_py_stmts_bindings(tree.body, mod_scope)
            _walk_py_sleeps(tree, mod_scope, added_lines, hits)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            hits = None
        if hits is not None:
            seen: set[int] = set()
            for line_no, desc, text in sorted(hits, key=lambda x: x[0]):
                if line_no not in seen:
                    seen.add(line_no)
                    err(findings, "FLAKY_SLEEP_IN_TEST", f"Flaky {desc} in added test line: {text.strip()[:90]}", file_diff.path, line_no)
            return
    for hunk in file_diff.hunks:
        for dl in hunk.added:
            if _is_comment(dl.text):
                continue
            for pat, desc in _SLEEP_PATTERNS:
                if pat.search(dl.text):
                    err(findings, "FLAKY_SLEEP_IN_TEST", f"Flaky {desc} in added test line: {dl.text.strip()[:90]}", file_diff.path, dl.line_no)
                    break


def _scan_text(text: str, source: str, line_no: int | None, config: Config, extra: list[tuple[re.Pattern[str], str]], findings: list[Finding]) -> None:
    if config.checks.block_local_paths:
        for pat, desc in _LOCAL_PATH_PATTERNS:
            if pat.search(text):
                err(findings, "LOCAL_PATH_LEAK", f"Found {desc} in {source}", source, line_no)
                break
    if config.checks.block_secrets:
        for pat, desc in _SECRET_PATTERNS:
            if pat.search(text):
                err(findings, "SECRET_LEAK", f"Potential {desc} detected in {source}", source, line_no)
                break
    if config.checks.block_ai_trailers:
        for pat, desc in _AI_TRAILER_PATTERNS:
            if pat.search(text):
                err(findings, "FORBIDDEN_AI_TRAILER", f"Found {desc} in {source}", source, line_no)
                break
    for pat, raw_pat in extra:
        if pat.search(text):
            err(findings, "BLOCKED_PATTERN_MATCH", f"Matched custom blocked pattern ({raw_pat!r}) in {source}", source, line_no)


def _check_budgets(metrics: DiffMetrics, config: Config, findings: list[Finding]) -> None:
    b = config.budget
    if metrics.binary_files:
        err(findings, "BINARY_FILES_IN_DIFF", f"Unexpected binary file(s): {', '.join(metrics.binary_files[:5])}", metrics.binary_files[0])
    if not metrics.prod_files:
        if b.require_prod_files:
            err(findings, "ZERO_PROD_FILES", "Diff touches 0 production files")
        elif not (b.allow_doc_changes and metrics.doc_files and not metrics.test_files and not metrics.binary_files):
            warn(findings, "ZERO_PROD_FILES", "Diff touches 0 production files")

    for code, label, actual, limit in (
        ("PROD_NET_BUDGET_EXCEEDED", "Production net lines", metrics.prod_net, b.max_prod_net_lines),
        ("PROD_ADDED_BUDGET_EXCEEDED", "Production added lines", metrics.prod_added, b.max_prod_added_lines),
        ("TEST_NET_BUDGET_EXCEEDED", "Test net lines", metrics.test_net, b.max_test_net_lines),
        ("TEST_ADDED_BUDGET_EXCEEDED", "Test added lines", metrics.test_added, b.max_test_added_lines),
    ):
        if limit is not None and actual > limit:
            err(findings, code, f"{label} (+{actual}) exceed budget (max {limit})")

    if not b.allow_doc_changes and metrics.doc_files:
        err(findings, "UNALLOWED_DOC_CHANGES", f"Doc changes disabled in {config.profile!r}: {', '.join(metrics.doc_files[:5])}", metrics.doc_files[0])

    reasons = [
        r
        for r in (
            f"prod net +{metrics.prod_net} > {b.warn_prod_net_lines}" if b.warn_prod_net_lines is not None and metrics.prod_net > b.warn_prod_net_lines else "",
            f"{len(metrics.prod_files)} prod files > {b.warn_prod_files}" if b.warn_prod_files is not None and len(metrics.prod_files) > b.warn_prod_files else "",
        )
        if r
    ]
    if reasons:
        warn(findings, "SLICE_SUGGESTED", f"Large change ({', '.join(reasons)}); consider splitting into smaller slices")


def _renamed_out_of_tests(old_path: str, new_path: str) -> bool:
    old_n, new_n = old_path.replace("\\", "/"), new_path.replace("\\", "/")
    if _TEST_FILE_RE.search(old_n) and not _TEST_FILE_RE.search(new_n):
        return True
    return classify_file(old_n) == "test" and classify_file(new_n) != "test"


def run_check(
    repo_root: str,
    config: Config,
    *,
    base_ref: str | None = None,
    head_ref: str | None = None,
    draft_paths: list[str] | None = None,
    fake_timers: bool = False,
    allow_dirty: bool = False,
    explicit_config: bool = False,
) -> CheckResult:
    """Run all objective `no-slop-pr check` rules against a git repository."""
    resolved_base = detect_base_ref(repo_root, base_ref)
    head_sha, branch = resolve_head_ref(repo_root, head_ref)
    auditing_live_head = head_ref is None or head_ref.strip() == "HEAD"
    findings: list[Finding] = []
    metrics = DiffMetrics()

    if auditing_live_head and not allow_dirty:
        dirty = get_dirty_tracked_files(repo_root)
        if dirty:
            err(findings, "DIRTY_TRACKED_WORKTREE", f"Commit or clean {len(dirty)} dirty tracked file(s): {', '.join(dirty[:4])}", dirty[0])

    for st in get_numstat(repo_root, resolved_base, head_sha):
        if st.path == DEFAULT_CONFIG_FILENAME or st.old_path == DEFAULT_CONFIG_FILENAME:
            (warn if explicit_config else err)(
                findings,
                "CONFIG_CHANGED_IN_DIFF",
                f"Diff modifies {DEFAULT_CONFIG_FILENAME}; gate rules load from {resolved_base} (pass --config explicitly for intentional config PRs)",
                DEFAULT_CONFIG_FILENAME,
            )
        if _is_ignored(st.path, config.checks.ignore_paths):
            continue
        if st.old_path is not None and config.checks.block_weakened_tests and _renamed_out_of_tests(st.old_path, st.path):
            err(findings, "WEAKENED_EXISTING_TEST", f"Test file renamed out of test discovery: {st.old_path} -> {st.path}", st.path)
        if st.is_pure_rename:
            continue
        if st.is_binary:
            metrics.binary_files.append(st.path)
            continue
        kind, added, deleted = classify_file(st.path), st.added or 0, st.deleted or 0
        if kind == "prod":
            metrics.prod_files.append(st.path)
            metrics.prod_added, metrics.prod_deleted = metrics.prod_added + added, metrics.prod_deleted + deleted
        elif kind == "test":
            metrics.test_files.append(st.path)
            metrics.test_added, metrics.test_deleted = metrics.test_added + added, metrics.test_deleted + deleted
        elif kind == "doc":
            metrics.doc_files.append(st.path)
            metrics.doc_added, metrics.doc_deleted = metrics.doc_added + added, metrics.doc_deleted + deleted

    _check_budgets(metrics, config, findings)

    extra = [(re.compile(p), p) for p in config.checks.extra_blocked_patterns]
    for fd in parse_unified_diff(get_unified_diff(repo_root, resolved_base, head_sha)):
        if _is_ignored(fd.path, config.checks.ignore_paths):
            continue
        if classify_file(fd.path) == "test":
            if config.checks.block_weakened_tests:
                _check_weakened_tests(fd, findings)
            if config.checks.block_flaky_sleep_in_tests:
                _check_flaky_sleeps(repo_root, fd, fake_timers, findings, head_ref=head_sha)
        for hunk in fd.hunks:
            for dl in hunk.added:
                _scan_text(dl.text, fd.path, dl.line_no, config, extra, findings)

    for sha, msg in get_commit_messages(repo_root, resolved_base, head_sha):
        for idx, line in enumerate(msg.splitlines(), start=1):
            _scan_text(line, f"commit:{sha[:8]}", idx, config, extra, findings)

    checked_drafts: list[str] = []
    for dp in draft_paths or []:
        try:
            with open(dp, "r", encoding="utf-8", errors="replace") as fh:
                for idx, line in enumerate(fh, start=1):
                    _scan_text(line.rstrip("\n"), dp, idx, config, extra, findings)
        except OSError as exc:
            raise ConfigError(f"Unable to read draft file {dp}: {exc}") from exc
        checked_drafts.append(dp)

    return CheckResult(config.profile, branch, head_sha, findings, resolved_base, metrics, checked_drafts)
