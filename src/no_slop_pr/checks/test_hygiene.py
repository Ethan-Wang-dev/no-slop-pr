"""Test honesty checks: weakened/skipped tests and flaky/aliased sleep detection."""

from __future__ import annotations

import ast
from collections import Counter
import re

from no_slop_pr.checks.diff import DiffLine, FileDiff
from no_slop_pr.git_ops import read_file_at_ref
from no_slop_pr.models import Finding, err, warn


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


def check_weakened_tests(file_diff: FileDiff, findings: list[Finding]) -> None:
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


def check_flaky_sleeps(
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
