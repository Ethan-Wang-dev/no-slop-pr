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

CODE_VIOLATION = "CHK-IMPORT-BOUNDARY"
CODE_RELAXED = "CHK-IMPORT-BOUNDARY-RELAXED"
CODE_AST_FALLBACK = "CHK-IMPORT-BOUNDARY-DEGRADED"
CODE_NATIVE_GATE_CHANGED = "CHK-IMPORT-BOUNDARY-NATIVE"
CODE_CONFIG_ERROR = "CHK-IMPORT-BOUNDARY-CONFIG"

# Strength as (python, other languages): an unset level blocks only Python.
_LEVEL_STRENGTH: dict[str | None, tuple[int, int]] = {
    "block": (1, 1),
    None: (1, 0),
    "warn": (0, 0),
}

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

_GOLANGCI_KIND = "golangci_depguard"
_ESLINT_KIND = "eslint_restricted_imports"

_NATIVE_GATE_BY_BASENAME = {
    ".golangci.yml": _GOLANGCI_KIND,
    ".golangci.yaml": _GOLANGCI_KIND,
    "DEPS.list": "deps_list",
    "import-restrictions.yaml": "k8s_import_restrictions",
    "import-restrictions.yml": "k8s_import_restrictions",
    "layersChecker.ts": "ts_layers_checker",
    "layersChecker.js": "ts_layers_checker",
    "deps_test.go": "go_deps_test",
}
_ESLINT_BASENAME_PREFIXES = (".eslintrc", "eslint.config.")

# General-purpose linter configs only matter when they configure an import gate.
_NATIVE_GATE_MARKERS = {
    _GOLANGCI_KIND: ("depguard",),
    _ESLINT_KIND: ("no-restricted-imports", "no-restricted-paths"),
}

# Public gate names that differ from the internal kind.
_GATE_NAME_BY_KIND = {_GOLANGCI_KIND: "depguard"}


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

    @property
    def extraction(self) -> str:
        return "ast" if self.language == "python" and not self.degraded_from_ast else "text"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "path": self.file,
            "line": self.line,
            "language": self.language,
            "import": self.imported,
            "matched_deny": self.matched_deny,
            "severity": self.severity,
            "extraction": self.extraction,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class BoundaryRelaxation:
    rule_id: str
    kind: str
    detail: str
    before: list[str] | None = None
    after: list[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"rule_id": self.rule_id, "kind": self.kind, "detail": self.detail}
        if self.before is not None:
            d["before"] = list(self.before)
        if self.after is not None:
            d["after"] = list(self.after)
        return d


@dataclass(frozen=True)
class NativeGateChange:
    path: str
    kind: str
    message: str

    @property
    def gate(self) -> str:
        return _GATE_NAME_BY_KIND.get(self.kind, self.kind)

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "gate": self.gate}


@dataclass
class ImportBoundaryReport:
    violations: list[BoundaryViolation] = field(default_factory=list)
    relaxations: list[BoundaryRelaxation] = field(default_factory=list)
    native_gate_changes: list[NativeGateChange] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    config_errors: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    rules_evaluated: list[str] = field(default_factory=list)
    files_scanned: int = 0
    degraded: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rules_evaluated": list(self.rules_evaluated),
            "files_scanned": self.files_scanned,
            "violations": [item.to_dict() for item in self.violations],
            "relaxations": [item.to_dict() for item in self.relaxations],
            "degraded": [dict(item) for item in self.degraded],
            "native_gates_changed": [item.to_dict() for item in self.native_gate_changes],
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


def glob_covers(a: str, b: str) -> bool:
    """Return whether glob ``a`` provably matches everything glob ``b`` matches.

    This is deliberately conservative: only equality, ``**`` and ``D/**`` count.
    """
    outer, inner = _normalize_path(a), _normalize_path(b)
    if outer == inner or outer == "**":
        return True
    if not outer.endswith("/**"):
        return False
    directory = outer.removesuffix("/**")
    return inner == directory or inner.startswith(directory + "/")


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
    if rule.level not in _LEVEL_STRENGTH:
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
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        warning = (
            f"{path}: Python AST parse failed ({type(exc).__name__}: {exc}); "
            "used text fallback, so rules without an explicit level only warn"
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


def _strip_bom(content: str) -> str:
    return content.removeprefix("\ufeff")


def extract_imports(path: str, content: str) -> tuple[list[ImportSpec], str | None]:
    """Return imports in line order, plus a warning if Python parsing degraded."""
    source = _strip_bom(content)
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

    Entries are compared by coverage, so replacing an entry with a broader
    ``deny`` or ``from``, or a narrower ``exclude``, is not a relaxation.
    """
    relaxations: list[BoundaryRelaxation] = []
    for rule_id, base in base_rules.items():
        head = head_rules.get(rule_id)
        if head is None:
            relaxations.append(BoundaryRelaxation(rule_id, "rule_deleted", "rule was removed"))
            continue

        lost_deny = [
            b for b in base.deny if not any(matches_deny_prefix(b, h) for h in head.deny)
        ]
        new_exclude = [
            h for h in head.exclude if not any(glob_covers(b, h) for b in base.exclude)
        ]
        lost_from = [
            b for b in base.from_globs if not any(glob_covers(h, b) for h in head.from_globs)
        ]
        for kind, label, entries, before, after in (
            ("deny_narrowed", "no longer denied", lost_deny, base.deny, head.deny),
            ("exclude_widened", "newly excluded", new_exclude, base.exclude, head.exclude),
            ("from_narrowed", "no longer covered", lost_from, base.from_globs, head.from_globs),
        ):
            if entries:
                detail = f"{label}: {', '.join(sorted(entries))}"
                relaxations.append(
                    BoundaryRelaxation(rule_id, kind, detail, list(before), list(after))
                )

        base_strength = _LEVEL_STRENGTH.get(base.level, (0, 0))
        head_strength = _LEVEL_STRENGTH.get(head.level, (0, 0))
        if any(h < b for b, h in zip(base_strength, head_strength)):
            before_level, after_level = base.level or "default", head.level or "default"
            relaxations.append(
                BoundaryRelaxation(
                    rule_id,
                    "level_downgraded",
                    f"level changed from {before_level} to {after_level}",
                    [before_level],
                    [after_level],
                )
            )
    return relaxations


def _native_gate_kind(path: str) -> str | None:
    basename = posixpath.basename(path)
    if basename.startswith(_ESLINT_BASENAME_PREFIXES):
        return _ESLINT_KIND
    return _NATIVE_GATE_BY_BASENAME.get(basename)


def detect_native_gate_changes(
    changed_paths: Sequence[str],
    *,
    old_paths: Sequence[str] = (),
    repo_root: str | None = None,
    base_ref: str | None = None,
    head_ref: str | None = None,
) -> list[NativeGateChange]:
    """Recognize touched native import-gate files, deduplicated by path.

    With ``repo_root`` and at least one ref, golangci and ESLint configs count
    only if some side configures an import restriction. Otherwise the filename
    alone decides.
    """
    refs = [ref for ref in (base_ref, head_ref) if ref]
    changes: dict[str, NativeGateChange] = {}
    for raw_path in (*changed_paths, *old_paths):
        path = _normalize_path(raw_path)
        kind = _native_gate_kind(path)
        if kind is None or path in changes:
            continue
        markers = _NATIVE_GATE_MARKERS.get(kind)
        if markers and repo_root is not None and refs:
            contents = [read_file_at_ref(repo_root, ref, path) or "" for ref in refs]
            if not any(marker in content for content in contents for marker in markers):
                continue
        gate = _GATE_NAME_BY_KIND.get(kind, kind)
        message = f"Native import gate file {path} ({gate}) changed; please review"
        changes[path] = NativeGateChange(path, kind, message)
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
    head_config_unparsable: bool = False,
) -> ImportBoundaryReport:
    """Check imports added between ``base_ref`` and ``head_ref`` against ``rules``.

    ``base_ref`` must be the merge base when base and head have diverged.
    Invalid rules are reported as config errors and are not used for scanning.
    ``base_rules`` and ``head_rules`` are only compared with each other to find
    relaxations; they are never enforced.
    """
    report = ImportBoundaryReport()

    # rules and head_rules are usually the same set, so report each error once.
    config_errors = dict.fromkeys([*validate_rules(rules), *validate_rules(head_rules or ())])
    for error in config_errors:
        report.config_errors.append(error)
        err(report.findings, CODE_CONFIG_ERROR, error)

    valid_rules = [rule for rule in rules if not validate_rule(rule)]
    report.rules_evaluated.extend(rule.rule_id for rule in valid_rules)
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

    _report_relaxations(report, base_rules, head_rules, head_config_unparsable)
    _report_native_gates(report, repo_root, base_ref, head_ref, numstats)
    return report


def _report_relaxations(
    report: ImportBoundaryReport,
    base_rules: Sequence[BoundaryRule] | None,
    head_rules: Sequence[BoundaryRule] | None,
    head_config_unparsable: bool,
) -> None:
    if head_config_unparsable:
        relaxations = [
            BoundaryRelaxation(
                "*",
                "head_config_unparsable",
                "the config at HEAD cannot be parsed, so its boundary rules cannot be compared",
            )
        ]
    elif base_rules is not None and head_rules is not None:
        relaxations = detect_rule_relaxations(
            {rule.rule_id: rule for rule in base_rules},
            {rule.rule_id: rule for rule in head_rules},
        )
    else:
        relaxations = []
    for relaxation in relaxations:
        report.relaxations.append(relaxation)
        message = f"[{relaxation.rule_id}] {relaxation.kind}: {relaxation.detail}"
        warn(report.findings, CODE_RELAXED, message)


def _report_native_gates(
    report: ImportBoundaryReport,
    repo_root: str,
    base_ref: str,
    head_ref: str,
    numstats: Sequence[FileStat],
) -> None:
    seen: set[str] = set()
    for stat in numstats:
        changes = detect_native_gate_changes(
            [stat.path],
            old_paths=[stat.old_path] if stat.old_path else [],
            repo_root=repo_root,
            base_ref=base_ref,
            head_ref=head_ref,
        )
        # A renamed gate can match under both names; that is still one changed file.
        for change in changes[:1]:
            if change.path in seen:
                continue
            seen.add(change.path)
            report.native_gate_changes.append(change)
            notice(report.findings, CODE_NATIVE_GATE_CHANGED, change.message, file=change.path)


def _extract_both_sides(
    path: str, head_content: str, base_path: str, base_content: str | None
) -> tuple[list[ImportSpec], list[ImportSpec], str | None]:
    """Extract head and base imports with the same extractor on both sides.

    Mixing AST and text extraction would make historical imports look new, so
    a Python syntax error on either side switches both sides to text.
    """
    head_specs, head_warning = extract_imports(path, head_content)
    base_specs: list[ImportSpec] = []
    base_warning: str | None = None
    if base_content is not None:
        base_specs, base_warning = extract_imports(base_path, base_content)

    if head_warning is None and base_warning is None:
        return head_specs, base_specs, None
    if head_warning is None:
        head_specs = _extract_python_fallback(path, _strip_bom(head_content))
    if base_warning is None and base_content is not None:
        base_specs = _extract_python_fallback(base_path, _strip_bom(base_content))
    return head_specs, base_specs, head_warning or f"base version of {base_warning}"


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
    report.files_scanned += 1

    base_path = stat.old_path or stat.path
    # Imports are only comparable when both versions are in the same language.
    base_content = (
        read_file_at_ref(repo_root, base_ref, base_path)
        if detect_language(base_path) == detect_language(stat.path)
        else None
    )
    head_specs, base_specs, warning = _extract_both_sides(
        stat.path, head_content, base_path, base_content
    )
    if warning is not None:
        report.warnings.append(warning)
        report.degraded.append({"path": stat.path, "reason": "python_syntax_error"})
        warn(report.findings, CODE_AST_FALLBACK, warning, file=stat.path)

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
    """An explicit level always wins; unset blocks only AST-parsed Python."""
    if rule.level is not None:
        return "error" if rule.level == "block" else "warning"
    return "error" if spec.language == "python" and not spec.fallback else "warning"
