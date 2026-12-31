"""CHK-IMPORT-BOUNDARY: delta-only enforcement of configured import boundaries.

Only imports added between base and head are checked, so historical violations
never block an unrelated change. Python is parsed with ``ast``. Go, JS/TS and
Rust use finite, comment- and string-aware text extraction.

Spelling of ``deny`` prefixes, always matched on whole path segments:

* Python: dotted modules (``pkg.internal``). Relative imports are resolved.
* Go and JS/TS: slash paths (``github.com/org/pkg``, ``@scope/pkg``). Relative
  JS/TS specifiers are compared as written (``../secret`` is not ``secret``).
* Rust: ``::`` paths (``crate::internal``), compared as written.

Non-goals: dynamic ``import(expr)``, computed ``require`` calls, nested Rust
block comments, and re-implementing native gates such as depguard or ESLint.
"""

from __future__ import annotations

import ast
import posixpath
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from typing import Any

from no_slop_pr.git_ops import FileStat, read_file_at_ref
from no_slop_pr.models import Finding, err, notice, warn

CODE_VIOLATION = "IMPORT_BOUNDARY_VIOLATION"
CODE_CONFIG_ERROR = "IMPORT_BOUNDARY_CONFIG_ERROR"
CODE_RELAXED = "IMPORT_BOUNDARY_RELAXED"
CODE_NATIVE_GATE_CHANGED = "IMPORT_BOUNDARY_NATIVE_GATE_CHANGED"
CODE_AST_FALLBACK = "IMPORT_BOUNDARY_AST_FALLBACK"

# None blocks Python but only warns elsewhere, so it sits between the two.
_LEVEL_STRICTNESS: dict[str | None, int] = {"block": 2, None: 1, "warn": 0}

_RULE_KEYS = frozenset({"from", "from_globs", "deny", "reason", "exclude", "level"})

_LANGUAGE_BY_EXTENSION = {
    ".py": "python",
    ".pyi": "python",
    ".go": "go",
    ".js": "js_ts",
    ".jsx": "js_ts",
    ".mjs": "js_ts",
    ".cjs": "js_ts",
    ".ts": "js_ts",
    ".tsx": "js_ts",
    ".mts": "js_ts",
    ".cts": "js_ts",
    ".rs": "rust",
}

_SEPARATOR_BY_LANGUAGE = {"python": ".", "go": "/", "js_ts": "/", "rust": "::"}

_NATIVE_GATE_BY_BASENAME = {
    ".golangci.yml": "golangci_depguard",
    ".golangci.yaml": "golangci_depguard",
    "DEPS.list": "deps_list",
    "import-restrictions.yaml": "k8s_import_restrictions",
    "import-restrictions.yml": "k8s_import_restrictions",
    "layersChecker.ts": "ts_layers_checker",
    "layersChecker.js": "ts_layers_checker",
    "deps_test.go": "go_deps_test",
    ".eslintrc": "eslint_restricted_imports",
    ".eslintrc.json": "eslint_restricted_imports",
    ".eslintrc.js": "eslint_restricted_imports",
    ".eslintrc.cjs": "eslint_restricted_imports",
    ".eslintrc.yml": "eslint_restricted_imports",
    ".eslintrc.yaml": "eslint_restricted_imports",
    "eslint.config.js": "eslint_restricted_imports",
    "eslint.config.mjs": "eslint_restricted_imports",
    "eslint.config.cjs": "eslint_restricted_imports",
    "eslint.config.ts": "eslint_restricted_imports",
}


# --------------------------------------------------------------------------
# Data models
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class BoundaryRule:
    """Files matching ``from_globs`` must not import anything under ``deny``."""

    rule_id: str
    from_globs: tuple[str, ...]
    deny: tuple[str, ...]
    reason: str
    exclude: tuple[str, ...] = ()
    level: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "from_globs": list(self.from_globs),
            "deny": list(self.deny),
            "reason": self.reason,
            "exclude": list(self.exclude),
            "level": self.level,
        }


@dataclass(frozen=True)
class ImportSpec:
    """One imported target; ``line`` is where its statement or entry starts."""

    target: str
    line: int
    language: str
    fallback: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BoundaryViolation:
    rule_id: str
    file: str
    line: int
    imported: str
    matched_deny: str
    language: str
    reason: str
    severity: str
    degraded_from_ast: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BoundaryRelaxation:
    rule_id: str
    kind: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class NativeGateChange:
    path: str
    kind: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ImportBoundaryReport:
    violations: list[BoundaryViolation] = field(default_factory=list)
    relaxations: list[BoundaryRelaxation] = field(default_factory=list)
    native_gate_changes: list[NativeGateChange] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    config_errors: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "violations": [item.to_dict() for item in self.violations],
            "relaxations": [item.to_dict() for item in self.relaxations],
            "native_gate_changes": [item.to_dict() for item in self.native_gate_changes],
            "warnings": list(self.warnings),
            "config_errors": list(self.config_errors),
            "findings": [
                {
                    "code": finding.code,
                    "severity": finding.severity,
                    "message": finding.message,
                    "file": finding.file,
                    "line": finding.line,
                }
                for finding in self.findings
            ],
        }


# --------------------------------------------------------------------------
# Globs and languages
# --------------------------------------------------------------------------


def _normalize_path(path: str) -> str:
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


@lru_cache(maxsize=512)
def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a repo-relative glob into an anchored regex.

    ``**/`` matches zero or more directories, ``**`` matches anything, ``*``
    and ``?`` never cross ``/``.
    """
    glob = _normalize_path(pattern)
    parts: list[str] = []
    index = 0
    while index < len(glob):
        at_segment_start = index == 0 or glob[index - 1] == "/"
        if at_segment_start and glob.startswith("**/", index):
            parts.append("(?:[^/]+/)*")
            while glob.startswith("**/", index):
                index += 3
        elif glob.startswith("**", index):
            parts.append(".*")
            index += 2
        else:
            char = glob[index]
            parts.append({"*": "[^/]*", "?": "[^/]"}.get(char) or re.escape(char))
            index += 1
    return re.compile(rf"\A{''.join(parts)}\Z", re.DOTALL)


def matches_any_glob(path: str, globs: Sequence[str]) -> bool:
    normalized = _normalize_path(path)
    return any(glob_to_regex(glob).match(normalized) for glob in globs)


def detect_language(path: str) -> str:
    extension = posixpath.splitext(_normalize_path(path))[1].lower()
    return _LANGUAGE_BY_EXTENSION.get(extension, "unknown")


# --------------------------------------------------------------------------
# Rule validation and parsing
# --------------------------------------------------------------------------


def _is_blank(value: str | None) -> bool:
    return not value or not value.strip()


def validate_rule(rule: BoundaryRule) -> list[str]:
    label = f"rule {rule.rule_id!r}"
    errors: list[str] = []
    if _is_blank(rule.rule_id):
        errors.append(f"{label}: rule_id is required and must be non-empty")
    if _is_blank(rule.reason):
        errors.append(f"{label}: reason is required and must be non-empty")
    for name, entries, required in (
        ("from_globs", rule.from_globs, True),
        ("deny", rule.deny, True),
        ("exclude", rule.exclude, False),
    ):
        if required and not entries:
            errors.append(f"{label}: {name} must contain at least one entry")
        if any(_is_blank(entry) for entry in entries):
            errors.append(f"{label}: {name} must not contain empty entries")
    if rule.level not in _LEVEL_STRICTNESS:
        errors.append(f"{label}: level must be 'block', 'warn' or omitted, got {rule.level!r}")
    return errors


def validate_rules(rules: Sequence[BoundaryRule]) -> list[str]:
    errors = [error for rule in rules for error in validate_rule(rule)]
    counts = Counter(rule.rule_id for rule in rules)
    errors.extend(f"duplicate rule_id {rule_id!r}" for rule_id, n in counts.items() if n > 1)
    return errors


def parse_rules_mapping(raw: Mapping[str, Any]) -> tuple[list[BoundaryRule], list[str]]:
    """Build rules from ``{rule_id: {from, deny, reason, exclude?, level?}}``.

    ``from_globs`` is accepted as an alias of ``from``. Rules with any error are
    omitted from the result, and every error names the offending rule.
    """
    if not isinstance(raw, Mapping):
        return [], ["import boundary rules must be a mapping of rule_id to rule"]
    rules: list[BoundaryRule] = []
    errors: list[str] = []
    for rule_id, body in raw.items():
        rule, rule_errors = _parse_rule(rule_id, body)
        errors.extend(rule_errors)
        if rule is not None:
            rules.append(rule)
    return rules, errors


def _parse_rule(rule_id: Any, body: Any) -> tuple[BoundaryRule | None, list[str]]:
    label = f"rule {rule_id!r}"
    if not isinstance(rule_id, str):
        return None, [f"{label}: rule_id must be a string"]
    if not isinstance(body, Mapping):
        return None, [f"{label}: must be a mapping"]

    errors = [f"{label}: unknown key {key!r}" for key in body if key not in _RULE_KEYS]
    if "from" in body and "from_globs" in body:
        errors.append(f"{label}: use either 'from' or 'from_globs', not both")

    from_key = "from_globs" if "from_globs" in body else "from"
    lists = {
        key: () if body.get(key) is None else body[key] for key in (from_key, "deny", "exclude")
    }
    type_errors = [
        f"{label}: {key} must be a list of strings"
        for key, value in lists.items()
        if not _is_string_list(value)
    ]
    type_errors.extend(
        f"{label}: {key} must be a string"
        for key in ("reason", "level")
        if not isinstance(body.get(key), (str, type(None)))
    )
    if type_errors:
        return None, errors + type_errors

    rule = BoundaryRule(
        rule_id=rule_id,
        from_globs=tuple(lists[from_key]),
        deny=tuple(lists["deny"]),
        reason=body.get("reason") or "",
        exclude=tuple(lists["exclude"]),
        level=body.get("level"),
    )
    errors.extend(validate_rule(rule))
    return (None if errors else rule), errors


def _is_string_list(value: Any) -> bool:
    return isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value)


# --------------------------------------------------------------------------
# Import extraction: Python
# --------------------------------------------------------------------------

_PY_FALLBACK_RE = re.compile(
    r"(?:^|;)[ \t]*(?:"
    r"from\b[ \t]*(?=[\w.])(?P<dots>\.*)[ \t]*(?P<module>[\w.]*)[ \t]+"
    r"import\b[ \t]*(?P<names>\([^()]*\)|[^\n;]*)"
    r"|import[ \t]+(?P<modules>[^\n;]+)"
    r")",
    re.MULTILINE,
)
_PY_NAME_RE = re.compile(r"\s*([^\W\d][\w.]*)")


def _line_at(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _join_dotted(base: str, name: str) -> str:
    if not base or not name:
        return base or name
    return base + name if base.endswith(".") else f"{base}.{name}"


def _resolve_relative(path: str, level: int, module: str) -> str:
    """Resolve a relative import against the directory that is its package.

    The directory is the package for both ``a/b/c.py`` and ``a/b/__init__.py``.
    Imports escaping the repository root keep their leading dots as a marker.
    """
    package = [part for part in posixpath.dirname(_normalize_path(path)).split("/") if part]
    keep = len(package) - (level - 1)
    base = ".".join(package[:keep]) if keep >= 0 else "." * level
    return _join_dotted(base, module)


def _from_import_targets(path: str, module: str, level: int, names: Sequence[str]) -> list[str]:
    """Return the module and each ``module.name``, since a name may be a submodule."""
    base = _resolve_relative(path, level, module) if level else module
    targets = [base] if base.strip(".") else []
    targets.extend(_join_dotted(base, name) for name in names if name != "*")
    if level:
        # In a src layout the importable name has no "src." prefix; emit both
        # spellings so relative imports cannot sidestep a rule on either one.
        targets.extend([t.removeprefix("src.") for t in targets if t.startswith("src.")])
    return targets


def _extract_python(path: str, content: str) -> tuple[list[ImportSpec], str | None]:
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError, RecursionError) as exc:
        warning = (
            f"{path}: Python AST parse failed ({type(exc).__name__}: {exc}); "
            "used text fallback, violations are downgraded to warnings"
        )
        return _extract_python_fallback(path, content), warning

    specs: list[ImportSpec] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [alias.name for alias in node.names]
            targets = _from_import_targets(path, node.module or "", node.level, names)
        else:
            continue
        specs.extend(ImportSpec(target, node.lineno, "python") for target in targets)
    return sorted(specs, key=lambda spec: spec.line), None


def _extract_python_fallback(path: str, content: str) -> list[ImportSpec]:
    code = re.sub(r"#[^\n]*", "", content)
    specs: list[ImportSpec] = []
    for match in _PY_FALLBACK_RE.finditer(code):
        if match["modules"] is not None:
            targets = _clause_names(match["modules"])
        else:
            names = _clause_names(match["names"])
            targets = _from_import_targets(path, match["module"], len(match["dots"]), names)
        line = _line_at(code, match.start())
        specs.extend(ImportSpec(target, line, "python", fallback=True) for target in targets)
    return specs


def _clause_names(clause: str) -> list[str]:
    matches = (_PY_NAME_RE.match(part) for part in clause.strip().strip("()").split(","))
    return [match.group(1) for match in matches if match]


# --------------------------------------------------------------------------
# Import extraction: Go, JS/TS, Rust
#
# Source is masked before matching: comments become blanks and string literals
# become NUL-delimited indexes, so import-like text inside either is invisible
# to the statement patterns. Newlines are kept, so line numbers stay correct.
# --------------------------------------------------------------------------


def _quoted(quote: str, *, multiline: bool = False) -> str:
    plain = rf"[^{quote}\\]" if multiline else rf"[^{quote}\\\n]"
    return rf"{quote}{plain}*(?:\\.{plain}*)*{quote}"


def _lexer(*tokens: str) -> re.Pattern[str]:
    comments = (r"//[^\n]*", r"/\*.*?(?:\*/|\Z)")
    return re.compile("|".join((*comments, *tokens)), re.DOTALL)


# A slash after one of these characters starts a regex literal, not a division.
_JS_REGEX_LITERAL = r"[=(,:\[!&|?{;]\s*/(?![*/])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\[\n])+/"

_GO_LEXER = _lexer("(?P<string>" + _quoted('"') + "|`[^`]*`)", _quoted("'"))
_JS_LEXER = _lexer(
    "(?P<string>" + _quoted('"') + "|" + _quoted("'") + ")",
    _quoted("`", multiline=True),
    _JS_REGEX_LITERAL,
)
_RUST_LEXER = _lexer(
    r'\b[bc]?r(?P<hashes>#*)".*?"(?P=hashes)',
    _quoted('"', multiline=True),
    r"'(?:\\.[^'\n]*|[^'\\\n])'",
)

_LITERAL = r"\x00(?P<literal>\d+)\x00"
_LITERAL_RE = re.compile(_LITERAL)

_GO_IMPORT_RE = re.compile(r"\bimport\b\s*(?:\([^()]*\)|(?:[\w.]+\s*)?" + _LITERAL + ")")

_JS_IMPORT_RE = re.compile(
    r"(?:^|[;}])[ \t]*(?P<keyword>import)\b"
    r"(?:(?:(?!\bimport\b)[\w$\s{},*])+?\bfrom\b)?\s*" + _LITERAL,
    re.MULTILINE,
)
_JS_EXPORT_RE = re.compile(
    r"(?:^|[;}])[ \t]*(?P<keyword>export)\b\s*(?:type\b\s*)?"
    r"(?:\*(?:\s*as\s+[\w$]+)?|\{[^{}]*\})\s*from\b\s*" + _LITERAL,
    re.MULTILINE,
)
_JS_REQUIRE_RE = re.compile(
    r"(?:(?<![\w$.])|(?<=\.\.\.))(?P<keyword>require)\s*\(\s*" + _LITERAL + r"\s*\)"
)

_RUST_IMPORT_RE = re.compile(
    r"\b(?:use\b(?P<tree>[\w\s:{},*#]+)"
    r"|extern\s+crate\s+(?P<crate>[\w#]+)(?:\s+as\s+\w+)?\s*);"
)
_RUST_TREE_RE = re.compile(r"([^{},]*)([{},]|\Z)")


def _mask_source(content: str, lexer: re.Pattern[str]) -> tuple[str, list[str]]:
    literals: list[str] = []

    def replace(match: re.Match[str]) -> str:
        newlines = "\n" * match.group().count("\n")
        literal = match.groupdict().get("string")
        if literal is None:
            return " " + newlines
        literals.append(literal[1:-1].strip())
        return f"\x00{len(literals) - 1}\x00{newlines}"

    # Dropping NULs from the input keeps the literal markers unambiguous.
    return lexer.sub(replace, content.replace("\x00", " ")), literals


def _extract_go(content: str) -> list[ImportSpec]:
    code, literals = _mask_source(content, _GO_LEXER)
    return [
        ImportSpec(literals[int(literal["literal"])], _line_at(code, literal.start()), "go")
        for statement in _GO_IMPORT_RE.finditer(code)
        for literal in _LITERAL_RE.finditer(code, statement.start(), statement.end())
    ]


def _extract_js_ts(content: str) -> list[ImportSpec]:
    code, literals = _mask_source(content, _JS_LEXER)
    specs = [
        ImportSpec(
            literals[int(match["literal"])], _line_at(code, match.start("keyword")), "js_ts"
        )
        for pattern in (_JS_IMPORT_RE, _JS_EXPORT_RE, _JS_REQUIRE_RE)
        for match in pattern.finditer(code)
    ]
    return sorted(specs, key=lambda spec: spec.line)


def _extract_rust(content: str) -> list[ImportSpec]:
    code, _ = _mask_source(content, _RUST_LEXER)
    specs: list[ImportSpec] = []
    for match in _RUST_IMPORT_RE.finditer(code):
        tree = match["tree"]
        targets = [match["crate"]] if tree is None else _expand_use_tree(tree)
        line = _line_at(code, match.start())
        specs.extend(ImportSpec(target, line, "rust") for target in targets)
    return specs


def _expand_use_tree(tree: str) -> list[str]:
    """Flatten ``a::{b, c::{self, d}}`` into ``a::b``, ``a::c``, ``a::c::d``."""
    targets: list[str] = []
    prefixes = [""]
    for chunk, delimiter in _RUST_TREE_RE.findall(tree):
        name = "".join(re.split(r"\sas\s", chunk, maxsplit=1)[0].split())
        path = prefixes[-1] + name
        if delimiter == "{":
            prefixes.append(path)
            continue
        if name:
            targets.append(path.removeprefix("::").removesuffix("::self").removesuffix("::*"))
        if delimiter == "}" and len(prefixes) > 1:
            prefixes.pop()
    return targets


_TEXT_EXTRACTORS: dict[str, Callable[[str], list[ImportSpec]]] = {
    "go": _extract_go,
    "js_ts": _extract_js_ts,
    "rust": _extract_rust,
}


def extract_imports(path: str, content: str) -> tuple[list[ImportSpec], str | None]:
    """Return imports in line order, plus a warning if Python parsing degraded."""
    source = content.removeprefix("\ufeff")
    language = detect_language(path)
    if language == "python":
        return _extract_python(path, source)
    extractor = _TEXT_EXTRACTORS.get(language)
    return (extractor(source) if extractor else []), None


# --------------------------------------------------------------------------
# Deny matching
# --------------------------------------------------------------------------


def matches_deny_prefix(imported: str, denied: str, language: str | None = None) -> bool:
    """Return whether ``denied`` is a whole-segment prefix of ``imported``.

    A known language fixes the separator. This is what lets single-segment
    rules (``requests``, ``tokio``) and dotted hosts (``github.com``) match
    their children. Without a language it is inferred from both operands.
    """
    separator = _SEPARATOR_BY_LANGUAGE.get(language or "") or next(
        (sep for sep in ("::", "/", ".") if sep in imported or sep in denied), "/"
    )
    deny_segments = _segments(denied, separator)
    if not deny_segments:
        return False
    return _segments(imported, separator)[: len(deny_segments)] == deny_segments


def _segments(value: str, separator: str) -> tuple[str, ...]:
    text = value.strip()
    if separator == ".":
        # Leading dots mark an import that escaped the repository root.
        leading = text[: len(text) - len(text.lstrip("."))]
        body = text.strip(".")
        return ((leading,) if leading else ()) + (tuple(body.split(".")) if body else ())
    if separator == "::":
        text = text.removeprefix("::")
    while text.endswith(separator):
        text = text.removesuffix(separator)
    return tuple(text.split(separator)) if text else ()


# --------------------------------------------------------------------------
# Relaxations and native gates
# --------------------------------------------------------------------------


def detect_rule_relaxations(
    base_rules: Mapping[str, BoundaryRule], head_rules: Mapping[str, BoundaryRule]
) -> list[BoundaryRelaxation]:
    """Report every way ``head_rules`` is weaker than ``base_rules``.

    Entries are compared literally: replacing one entry with another counts as
    losing it, because broader coverage cannot be proven for every language.
    """
    relaxations: list[BoundaryRelaxation] = []
    for rule_id, base in base_rules.items():
        head = head_rules.get(rule_id)
        if head is None:
            relaxations.append(BoundaryRelaxation(rule_id, "rule_deleted", "rule was removed"))
            continue
        for kind, label, entries in (
            ("deny_narrowed", "no longer denied", set(base.deny) - set(head.deny)),
            ("exclude_widened", "newly excluded", set(head.exclude) - set(base.exclude)),
            ("from_narrowed", "no longer covered", set(base.from_globs) - set(head.from_globs)),
        ):
            if entries:
                detail = f"{label}: {', '.join(sorted(entries))}"
                relaxations.append(BoundaryRelaxation(rule_id, kind, detail))
        if _LEVEL_STRICTNESS.get(head.level, 0) < _LEVEL_STRICTNESS.get(base.level, 0):
            detail = f"level changed from {base.level or 'default'} to {head.level or 'default'}"
            relaxations.append(BoundaryRelaxation(rule_id, "level_downgraded", detail))
    return relaxations


def detect_native_gate_changes(
    changed_paths: Sequence[str], *, old_paths: Sequence[str] = ()
) -> list[NativeGateChange]:
    """Recognize touched native import-gate files, deduplicated by path and kind."""
    changes: dict[tuple[str, str], NativeGateChange] = {}
    for raw_path in (*changed_paths, *old_paths):
        path = _normalize_path(raw_path)
        kind = _NATIVE_GATE_BY_BASENAME.get(posixpath.basename(path))
        if kind is None:
            continue
        message = (
            f"Native import gate {path} ({kind}) changed; "
            "review its diff for relaxed import boundaries"
        )
        changes.setdefault((path, kind), NativeGateChange(path, kind, message))
    return list(changes.values())


# --------------------------------------------------------------------------
# Evaluation
# --------------------------------------------------------------------------


def evaluate_import_boundaries(
    repo_root: str,
    base_ref: str,
    head_ref: str,
    rules: Sequence[BoundaryRule],
    numstats: Sequence[FileStat],
    *,
    base_rules: Sequence[BoundaryRule] | None = None,
    head_rules: Sequence[BoundaryRule] | None = None,
) -> ImportBoundaryReport:
    """Check imports added between ``base_ref`` and ``head_ref`` against ``rules``.

    Invalid rules are reported as config errors and are not used for scanning.
    """
    report = ImportBoundaryReport()

    # rules and head_rules are usually the same set, so report each error once.
    config_errors = dict.fromkeys([*validate_rules(rules), *validate_rules(head_rules or ())])
    for error in config_errors:
        report.config_errors.append(error)
        err(report.findings, CODE_CONFIG_ERROR, error)

    if base_rules is not None and head_rules is not None:
        for relaxation in detect_rule_relaxations(
            {rule.rule_id: rule for rule in base_rules},
            {rule.rule_id: rule for rule in head_rules},
        ):
            report.relaxations.append(relaxation)
            message = f"[{relaxation.rule_id}] {relaxation.kind}: {relaxation.detail}"
            warn(report.findings, CODE_RELAXED, message)

    for change in detect_native_gate_changes(
        [stat.path for stat in numstats],
        old_paths=[stat.old_path for stat in numstats if stat.old_path],
    ):
        report.native_gate_changes.append(change)
        notice(report.findings, CODE_NATIVE_GATE_CHANGED, change.message, file=change.path)

    valid_rules = [rule for rule in rules if not validate_rule(rule)]
    for stat in numstats:
        if stat.is_binary or detect_language(stat.path) == "unknown":
            continue
        applicable = [
            rule
            for rule in valid_rules
            if matches_any_glob(stat.path, rule.from_globs)
            and not matches_any_glob(stat.path, rule.exclude)
        ]
        if applicable:
            _scan_file(report, repo_root, base_ref, head_ref, applicable, stat)
    return report


def _scan_file(
    report: ImportBoundaryReport,
    repo_root: str,
    base_ref: str,
    head_ref: str,
    rules: Sequence[BoundaryRule],
    stat: FileStat,
) -> None:
    head_content = read_file_at_ref(repo_root, head_ref, stat.path)
    if head_content is None:
        return
    head_specs, warning = extract_imports(stat.path, head_content)
    if warning is not None:
        report.warnings.append(warning)
        warn(report.findings, CODE_AST_FALLBACK, warning, file=stat.path)

    base_path = stat.old_path or stat.path
    base_content = read_file_at_ref(repo_root, base_ref, base_path)
    base_specs = [] if base_content is None else extract_imports(base_path, base_content)[0]
    base_targets = {spec.target for spec in base_specs}

    # Sorting by target puts a parent module before the names imported from it.
    added = sorted(
        (spec for spec in head_specs if spec.target not in base_targets),
        key=lambda spec: (spec.line, spec.target),
    )
    for rule in rules:
        _check_rule(report, rule, stat.path, added)


def _check_rule(
    report: ImportBoundaryReport, rule: BoundaryRule, path: str, added: Sequence[ImportSpec]
) -> None:
    reported: list[ImportSpec] = []
    for spec in added:
        matched_deny = next(
            (deny for deny in rule.deny if matches_deny_prefix(spec.target, deny, spec.language)),
            None,
        )
        if matched_deny is None:
            continue
        # One finding per statement: skip repeats, and skip "pkg.sub.name" when
        # "pkg.sub" from the same line was already reported.
        if any(
            prior.line == spec.line
            and matches_deny_prefix(spec.target, prior.target, spec.language)
            for prior in reported
        ):
            continue
        reported.append(spec)

        violation = BoundaryViolation(
            rule_id=rule.rule_id,
            file=path,
            line=spec.line,
            imported=spec.target,
            matched_deny=matched_deny,
            language=spec.language,
            reason=rule.reason,
            severity=_severity(rule, spec),
            degraded_from_ast=spec.fallback,
        )
        report.violations.append(violation)
        emit = err if violation.severity == "error" else warn
        message = (
            f"[{rule.rule_id}] new import {spec.target!r} is denied by "
            f"{matched_deny!r}: {rule.reason}"
        )
        emit(report.findings, CODE_VIOLATION, message, file=path, line=spec.line)


def _severity(rule: BoundaryRule, spec: ImportSpec) -> str:
    if spec.fallback:
        return "warning"
    level = rule.level or ("block" if spec.language == "python" else "warn")
    return "error" if level == "block" else "warning"
