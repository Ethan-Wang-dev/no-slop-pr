"""Deterministic zero-token pre-hydrator for AST/symbol-bounded repository context (Layer 1)."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
from typing import Any, Sequence

from no_slop_pr.checks import LOCKFILES, classify_file
from no_slop_pr.git_ops import run_git
from no_slop_pr.models import TaskBrief

DEFAULT_HYDRATE_MAX_BYTES = 25_000
DEFAULT_MAX_FILE_LINES = 350
DEFAULT_WINDOW_LINES = 25
_MAX_FILE_READ_BYTES = 2_000_000
_MAX_SCAN_FILES = 200
_MAX_SCAN_FILE_BYTES = 200_000
_MAX_WALK_FILES = 2_000
_MAX_IMPORTS_LINES = 30
_MAX_RELATED_TESTS = 12
_MAX_TEST_SYMBOLS_PER_FILE = 12
_MAX_CANDIDATE_SYMBOLS = 24
_MAX_FALLBACK_FILES = 5
_MAX_CONTRACT_HEADER_BYTES = 1_200

_SKIP_DIR_PARTS: frozenset[str] = frozenset({
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".tox",
    ".nox",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".next",
    ".nuxt",
    "dist",
    "build",
    "target",
})

_BINARY_OR_ASSET_EXTS: frozenset[str] = frozenset({
    ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tif", ".tiff",
    ".pdf", ".zip", ".tar", ".gz", ".tgz", ".xz", ".bz2", ".7z",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp3", ".mp4", ".mov", ".avi", ".wav", ".ogg", ".flac",
    ".pyc", ".pyo", ".so", ".dylib", ".dll", ".exe", ".o", ".a", ".class", ".jar", ".wasm",
    ".sqlite", ".db", ".bin", ".dat",
})

_SECRET_EXACT_NAMES: frozenset[str] = frozenset({
    ".env",
    ".envrc",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "credentials",
    "credentials.json",
})

_SECRET_EXTS: frozenset[str] = frozenset({
    ".env", ".pem", ".key", ".p12", ".pfx", ".jks", ".keystore",
})

_GENERIC_BASENAMES: frozenset[str] = frozenset({
    "__init__.py", "main.py", "app.py", "index.js", "index.ts", "index.tsx",
    "mod.rs", "lib.rs", "main.go", "readme.md", "changelog.md", "license",
})

_GENERIC_STEMS: frozenset[str] = frozenset({
    "__init__", "index", "main", "mod", "lib", "app", "init",
})

_FILE_EXT_TAILS: frozenset[str] = frozenset({
    "py", "pyi", "ts", "tsx", "mts", "cts", "js", "jsx", "mjs", "cjs",
    "go", "rs", "java", "kt", "kts", "c", "cc", "cpp", "cxx", "h", "hpp",
    "cs", "rb", "php", "sh", "bash", "zsh", "swift", "scala", "lua", "ex", "exs",
    "json", "yml", "yaml", "toml", "ini", "cfg", "md", "mdx", "rst", "txt",
    "sql", "html", "css", "scss", "xml", "svg", "png", "jpg", "jpeg", "gif", "webp",
})

_SYMBOL_STOPWORDS: frozenset[str] = frozenset({
    "true", "false", "none", "null", "undefined", "self", "cls", "this", "super",
    "def", "class", "return", "import", "from", "async", "await", "yield", "raise",
    "try", "except", "finally", "with", "for", "while", "if", "elif", "else",
    "pass", "break", "continue", "lambda", "assert", "print", "test", "tests",
    "file", "line", "lines", "path", "paths", "error", "errors", "warning",
    "exception", "traceback", "valueerror", "typeerror", "attributeerror",
    "keyerror", "indexerror", "runtimeerror", "oserror", "ioerror", "assertionerror",
    "string", "object", "array", "number", "boolean", "dict", "list", "tuple", "set",
    "todo", "fixme", "note", "http", "https", "json", "yaml", "html", "utf",
    "readme", "changelog", "github", "issue", "pull", "request", "commit", "branch",
    # Python builtins and common ultra-generic identifiers (Val-B UX 2)
    "int", "str", "len", "dict", "list", "set", "type", "open", "id", "all", "any",
    "min", "max", "sum", "next", "iter", "bool", "float", "bytes", "range", "repr",
    "hash", "vars", "help", "eval", "exec", "sort", "sorted", "reversed", "filter",
    "enumerate", "isinstance", "issubclass", "getattr", "setattr", "hasattr", "delattr",
    "callable", "object", "format", "round", "slice", "super", "staticmethod",
    "classmethod", "property", "now", "key", "val", "res", "err", "out", "tmp",
    "url", "app", "run",
})

_URL_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]*://[^\s)\]>\"']+")
_PY_TRACEBACK_RE = re.compile(r"""File\s+["']([^"'\n]+)["'],\s+line\s+(\d+)""")
_PATH_LINE_RE = re.compile(
    r"""(?<![A-Za-z0-9_:/\\])([A-Za-z0-9_./\\-]+\.[A-Za-z0-9]{1,10}):(\d+)(?::\d+)?\b"""
)
_SLASH_PATH_RE = re.compile(
    r"""(?<![A-Za-z0-9_:])((?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,10})(?![A-Za-z0-9_/-])"""
)
_BARE_FILE_RE = re.compile(
    r"""(?<![A-Za-z0-9_./\\-])([A-Za-z0-9_-]+\.(?:py|ts|tsx|js|jsx|mjs|cjs|go|rs|java|kt|c|cc|cpp|h|hpp|rb|php|sh|swift|scala|lua|toml|yml|yaml|json))(?![A-Za-z0-9_./\\-])""",
    re.IGNORECASE,
)
_DOTTED_SYM_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]+)+)\b")
_SNAKE_SYM_RE = re.compile(r"\b([a-z_][a-z0-9]*(?:_[a-z0-9]+)+)\b")
_CAMEL_SYM_RE = re.compile(r"\b([A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*)\b")
_BACKTICK_SYM_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_]{2,})(?:\(\))?`")
_CALL_SYM_RE = re.compile(r"\b([a-zA-Z_][a-zA-Z0-9_]{2,})\s*\(")


@dataclass
class HydrationResult:
    context_block: str
    files_included: list[str] = field(default_factory=list)
    symbols_matched: list[str] = field(default_factory=list)
    related_tests: list[str] = field(default_factory=list)
    bytes_total: int = 0
    truncated: bool = False

    def to_stats_dict(self) -> dict[str, Any]:
        return {
            "files_included": list(self.files_included),
            "symbols_matched": list(self.symbols_matched),
            "related_tests": list(self.related_tests),
            "bytes_total": self.bytes_total,
            "truncated": self.truncated,
        }


def _norm_posix(raw: str) -> str:
    cleaned = raw.strip().strip("`\"'()[]{}<>,;:!?").rstrip(".").replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _is_skipped_rel_path(rel_posix: str) -> bool:
    if not rel_posix or "\x00" in rel_posix:
        return True
    parts = [p for p in rel_posix.split("/") if p]
    if any(p in _SKIP_DIR_PARTS for p in parts):
        return True
    base = parts[-1].lower()
    if base in LOCKFILES:
        return True
    if (
        base in _SECRET_EXACT_NAMES
        or base.startswith(".env.")
        or "secret" in base
        or "credential" in base
    ):
        return True
    _, ext = os.path.splitext(base)
    if ext in _BINARY_OR_ASSET_EXTS or ext in _SECRET_EXTS:
        return True
    return False


def _is_binary_file(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            chunk = fh.read(4096)
        return b"\x00" in chunk
    except OSError:
        return True


def _safe_resolve_file(real_root: Path, raw_path: str) -> tuple[str, Path] | None:
    """Resolve `raw_path` strictly inside `real_root`, rejecting symlink escapes, binaries, lockfiles, and skipped dirs."""
    if not raw_path or "\x00" in raw_path:
        return None
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned:
        return None
    is_abs = os.path.isabs(cleaned)
    if not is_abs:
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        if not cleaned or _is_skipped_rel_path(cleaned):
            return None
        cand = real_root / cleaned
    else:
        cand = Path(cleaned)

    try:
        resolved = cand.resolve(strict=True)
    except OSError:
        return None

    try:
        rel_obj = resolved.relative_to(real_root)
    except ValueError:
        return None
    if resolved == real_root or not resolved.is_file():
        return None

    rel_posix = rel_obj.as_posix()
    if _is_skipped_rel_path(rel_posix):
        return None
    try:
        if resolved.stat().st_size > _MAX_FILE_READ_BYTES:
            return None
    except OSError:
        return None
    if _is_binary_file(resolved):
        return None
    return rel_posix, resolved


def _resolve_git_base_ref(real_root: Path, base_ref: str | None) -> tuple[bool, str | None]:
    """Return `(is_git_repo, resolved_commit_sha_or_none)` strictly matching `real_root`."""
    rc, top, _ = run_git(str(real_root), ["rev-parse", "--show-toplevel"])
    if rc != 0 or not top.strip():
        return False, None
    try:
        top_real = Path(top.strip()).resolve()
    except OSError:
        return False, None
    if top_real != real_root:
        return False, None
    candidates: list[str] = []
    if base_ref and base_ref.strip():
        candidates.append(base_ref.strip())
    candidates.append("HEAD")
    for candidate in candidates:
        if not candidate or candidate.startswith("-"):
            continue
        rc_v, sha_out, _ = run_git(str(real_root), ["rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"])
        if rc_v == 0 and sha_out.strip():
            return True, sha_out.strip()
    return True, None


def _read_git_blob_text(
    real_root: Path,
    git_ref: str,
    rel_posix: str,
    *,
    max_bytes: int = _MAX_FILE_READ_BYTES,
) -> str | None:
    """Read a tracked regular file's content strictly from `git_ref`, refusing skipped/oversized/binary blobs."""
    if not rel_posix or rel_posix.startswith("/") or ".." in rel_posix.split("/") or _is_skipped_rel_path(rel_posix):
        return None
    rc_s, size_out, _ = run_git(str(real_root), ["cat-file", "-s", f"{git_ref}:{rel_posix}"])
    if rc_s != 0:
        return None
    try:
        size = int(size_out.strip())
    except ValueError:
        return None
    if size < 0 or size > max_bytes:
        return None
    rc_b, content, _ = run_git(str(real_root), ["show", f"{git_ref}:{rel_posix}"])
    if rc_b != 0 or "\x00" in content[:4096]:
        return None
    return content


def _read_source_text(
    real_root: Path,
    rel_posix: str,
    *,
    git_ref: str | None = None,
    tracked_set: set[str] | None = None,
    max_bytes: int = _MAX_FILE_READ_BYTES,
) -> tuple[str, str] | None:
    """Return `(norm_rel_posix, text)` reading from `git_ref` when in a git repo, else safe filesystem read."""
    if git_ref is not None:
        if tracked_set is not None and rel_posix not in tracked_set:
            return None
        content = _read_git_blob_text(real_root, git_ref, rel_posix, max_bytes=max_bytes)
        if content is None:
            return None
        return rel_posix, content
    res = _safe_resolve_file(real_root, rel_posix)
    if res is None:
        return None
    norm_rel, resolved = res
    if tracked_set is not None and norm_rel not in tracked_set:
        return None
    try:
        if resolved.stat().st_size > max_bytes:
            return None
        return norm_rel, resolved.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _list_repo_files(
    real_root: Path,
    *,
    is_git_repo: bool = False,
    git_ref: str | None = None,
) -> list[str]:
    """List regular tracked files strictly from `git ls-tree <git_ref>` in git repos; bounded non-symlink walk otherwise."""
    if is_git_repo:
        if git_ref is None:
            return []
        rc, out, _ = run_git(str(real_root), ["ls-tree", "-r", "-z", git_ref])
        if rc != 0:
            return []
        files: set[str] = set()
        for entry in out.split("\x00"):
            if not entry or "\t" not in entry:
                continue
            meta, path = entry.split("\t", 1)
            meta_parts = meta.split()
            if len(meta_parts) < 2 or meta_parts[0] not in ("100644", "100755") or meta_parts[1] != "blob":
                continue
            norm = path.replace("\\", "/")
            if norm and not _is_skipped_rel_path(norm):
                files.add(norm)
        return sorted(files)

    collected: list[str] = []
    for dirpath, dirnames, filenames in os.walk(str(real_root), followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIR_PARTS)
        for fname in sorted(filenames):
            full = Path(dirpath) / fname
            if full.is_symlink():
                continue
            try:
                rel = full.relative_to(real_root).as_posix()
            except ValueError:
                continue
            if not _is_skipped_rel_path(rel):
                collected.append(rel)
                if len(collected) >= _MAX_WALK_FILES:
                    return collected
    return collected


def _extract_paths_and_lines(
    texts: Sequence[str],
    real_root: Path,
    tracked_files: Sequence[str],
    *,
    is_git_repo: bool = False,
) -> tuple[list[str], dict[str, set[int]]]:
    """Parse explicit file paths and line numbers from brief text fields, validated strictly within `real_root` / `tracked_files`."""
    tracked_set = set(tracked_files)
    by_basename: dict[str, list[str]] = {}
    for rel in tracked_files:
        bn = os.path.basename(rel).lower()
        by_basename.setdefault(bn, []).append(rel)

    ordered_files: list[str] = []
    seen_files: set[str] = set()
    line_hits: dict[str, set[int]] = {}

    def _resolve_candidate(raw_cand: str) -> str | None:
        norm = _norm_posix(raw_cand)
        if not norm or _is_skipped_rel_path(norm):
            return None
        if is_git_repo:
            if norm in tracked_set:
                return norm
            if os.path.isabs(norm):
                parts = [p for p in norm.split("/") if p]
                for i in range(1, len(parts)):
                    suffix = "/".join(parts[i:])
                    if suffix in tracked_set and not _is_skipped_rel_path(suffix):
                        return suffix
            return None
        hit = _safe_resolve_file(real_root, norm)
        if hit is None and os.path.isabs(norm):
            parts = [p for p in norm.split("/") if p]
            for i in range(1, len(parts)):
                suffix = "/".join(parts[i:])
                if suffix in tracked_set:
                    hit = _safe_resolve_file(real_root, suffix)
                    if hit is not None:
                        break
        if hit is None:
            return None
        return hit[0]

    def _add_resolved(raw_cand: str, line_no: int | None = None) -> bool:
        rel = _resolve_candidate(raw_cand)
        if rel is None:
            return False
        if rel not in seen_files:
            seen_files.add(rel)
            ordered_files.append(rel)
        if line_no is not None and line_no >= 1:
            line_hits.setdefault(rel, set()).add(line_no)
        return True

    for raw_text in texts:
        if not raw_text:
            continue
        cleaned = _URL_RE.sub(" ", raw_text)

        for m in _PY_TRACEBACK_RE.finditer(cleaned):
            _add_resolved(_norm_posix(m.group(1)), int(m.group(2)))

        for m in _PATH_LINE_RE.finditer(cleaned):
            cand = _norm_posix(m.group(1))
            ln = int(m.group(2))
            if not _add_resolved(cand, ln) and "/" not in cand:
                bn = cand.lower()
                if bn not in _GENERIC_BASENAMES:
                    for rel in by_basename.get(bn, ())[:2]:
                        _add_resolved(rel, ln)

        for m in _SLASH_PATH_RE.finditer(cleaned):
            _add_resolved(_norm_posix(m.group(1)))

        for m in _BARE_FILE_RE.finditer(cleaned):
            cand = _norm_posix(m.group(1))
            if _add_resolved(cand):
                continue
            bn = cand.lower()
            if bn not in _GENERIC_BASENAMES:
                for rel in by_basename.get(bn, ())[:2]:
                    _add_resolved(rel)

    return ordered_files, line_hits


def _is_valid_symbol(sym: str) -> bool:
    if not sym or len(sym) <= 3 or len(sym) > 80:
        return False
    low = sym.lower()
    if low in _SYMBOL_STOPWORDS:
        return False
    if "." in sym:
        parts = sym.split(".")
        if parts[-1].lower() in _FILE_EXT_TAILS or parts[-1].lower() in _SYMBOL_STOPWORDS:
            return False
        if len(parts[-1]) <= 3:
            return False
        if any(not p or p[0].isdigit() for p in parts):
            return False
    return True


def _extract_symbols(texts: Sequence[str]) -> list[str]:
    """Extract deterministic candidate symbol identifiers (snake_case, CamelCase, dotted, backticked, calls)."""
    ordered: list[str] = []
    seen: set[str] = set()

    def _add(sym: str) -> None:
        if sym in seen or not _is_valid_symbol(sym):
            return
        seen.add(sym)
        ordered.append(sym)

    for raw_text in texts:
        if not raw_text:
            continue
        cleaned = _URL_RE.sub(" ", raw_text)
        for m in _DOTTED_SYM_RE.finditer(cleaned):
            full = m.group(1)
            if _is_valid_symbol(full):
                _add(full)
                parts = full.split(".")
                if len(parts) >= 2:
                    _add(f"{parts[-2]}.{parts[-1]}")
                _add(parts[-1])
        for m in _BACKTICK_SYM_RE.finditer(cleaned):
            _add(m.group(1))
        for m in _CALL_SYM_RE.finditer(cleaned):
            _add(m.group(1))
        for m in _SNAKE_SYM_RE.finditer(cleaned):
            _add(m.group(1))
        for m in _CAMEL_SYM_RE.finditer(cleaned):
            _add(m.group(1))

    return ordered[:_MAX_CANDIDATE_SYMBOLS]


def _merge_ranges(ranges: Sequence[tuple[int, int]], total_lines: int) -> list[tuple[int, int]]:
    clamped: list[tuple[int, int]] = []
    for start, end in ranges:
        s = max(1, min(total_lines, start))
        e = max(s, min(total_lines, end))
        clamped.append((s, e))
    if not clamped:
        return []
    clamped.sort()
    merged: list[tuple[int, int]] = [clamped[0]]
    for s, e in clamped[1:]:
        ps, pe = merged[-1]
        if s <= pe + 2:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def _format_line_ranges(lines: Sequence[str], ranges: Sequence[tuple[int, int]]) -> str:
    total = len(lines)
    merged = _merge_ranges(ranges, total)
    if not merged:
        return ""
    width = len(str(max(e for _, e in merged)))
    out: list[str] = []
    prev_end = 0
    for start, end in merged:
        if prev_end == 0 and start > 1:
            out.append(f"[... omitted {start - 1} leading lines (1-{start - 1}) ...]")
        elif prev_end > 0 and start > prev_end + 1:
            omitted = start - prev_end - 1
            out.append(f"[... omitted {omitted} lines ({prev_end + 1}-{start - 1}) ...]")
        for lineno in range(start, end + 1):
            out.append(f"{lineno:>{width}} | {lines[lineno - 1]}")
        prev_end = end
    if prev_end < total:
        out.append(f"[... omitted {total - prev_end} trailing lines ({prev_end + 1}-{total}) ...]")
    return "\n".join(out)


def _clip_head_tail(lines: Sequence[str], max_file_lines: int) -> str:
    total = len(lines)
    if total <= max_file_lines:
        return _format_line_ranges(lines, [(1, total)])
    head = min(total // 2, max(10, (max_file_lines * 2) // 3))
    tail = min(total - head - 1, max(5, max_file_lines // 3))
    if head + tail >= total:
        head = max(1, total - 2)
        tail = 1
    omitted = total - head - tail
    width = len(str(total))
    out = [f"{i:>{width}} | {lines[i - 1]}" for i in range(1, head + 1)]
    out.append(f"[... omitted {omitted} lines ({head + 1}-{total - tail}) ...]")
    out.extend(f"{i:>{width}} | {lines[i - 1]}" for i in range(total - tail + 1, total + 1))
    return "\n".join(out)


def _node_start_line(node: ast.AST) -> int:
    start = getattr(node, "lineno", 1)
    for dec in getattr(node, "decorator_list", ()):
        dec_ln = getattr(dec, "lineno", start)
        if dec_ln < start:
            start = dec_ln
    return start


def _bound_block_ranges(
    start: int,
    end: int,
    hit_lines: set[int],
    max_file_lines: int,
    window_lines: int,
) -> list[tuple[int, int]]:
    if end - start + 1 <= max_file_lines:
        return [(start, end)]
    inner_hits = sorted(ln for ln in hit_lines if start <= ln <= end)
    if inner_hits:
        ranges = [(start, min(end, start + 5))]
        for ln in inner_hits:
            ranges.append((max(start, ln - window_lines), min(end, ln + window_lines)))
        return ranges
    head = max(10, (max_file_lines * 2) // 3)
    tail = max(5, max_file_lines // 3)
    return [(start, min(end, start + head - 1)), (max(start, end - tail + 1), end)]


def _extract_python_ast_snippet(
    text: str,
    lines: Sequence[str],
    symbols: Sequence[str],
    hit_lines: set[int],
    *,
    max_file_lines: int,
    window_lines: int,
) -> tuple[str | None, list[str]]:
    """Extract Python AST symbol/line-bounded blocks with module imports header."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None, []

    sym_set = set(symbols)
    import_ranges: list[tuple[int, int]] = []
    import_count = 0
    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            s = getattr(stmt, "lineno", 1)
            e = getattr(stmt, "end_lineno", s) or s
            if import_count + (e - s + 1) <= _MAX_IMPORTS_LINES:
                import_ranges.append((s, e))
                import_count += e - s + 1

    block_ranges: list[tuple[int, int]] = []
    matched_syms: list[str] = []
    seen_syms: set[str] = set()
    covered_hits: set[int] = set()

    def _rec_sym(name: str) -> None:
        if name not in seen_syms:
            seen_syms.add(name)
            matched_syms.append(name)

    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            s = _node_start_line(stmt)
            e = getattr(stmt, "end_lineno", s) or s
            sym_hit = stmt.name in sym_set
            line_hit = any(s <= ln <= e for ln in hit_lines)
            if sym_hit or line_hit:
                if sym_hit:
                    _rec_sym(stmt.name)
                elif line_hit:
                    _rec_sym(stmt.name)
                for ln in hit_lines:
                    if s <= ln <= e:
                        covered_hits.add(ln)
                block_ranges.extend(_bound_block_ranges(s, e, hit_lines, max_file_lines, window_lines))
        elif isinstance(stmt, ast.ClassDef):
            cs = _node_start_line(stmt)
            ce = getattr(stmt, "end_lineno", cs) or cs
            class_sym_hit = stmt.name in sym_set
            matched_methods: list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, int, int, str]] = []
            for item in stmt.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    ms = _node_start_line(item)
                    me = getattr(item, "end_lineno", ms) or ms
                    dotted = f"{stmt.name}.{item.name}"
                    m_sym = dotted in sym_set or item.name in sym_set
                    m_line = any(ms <= ln <= me for ln in hit_lines)
                    if m_sym or m_line:
                        matched_methods.append((item, ms, me, dotted if dotted in sym_set else item.name))
            class_line_hit = any(cs <= ln <= ce for ln in hit_lines)
            if not (class_sym_hit or matched_methods or class_line_hit):
                continue
            if class_sym_hit:
                _rec_sym(stmt.name)
            for _, ms, me, label in matched_methods:
                _rec_sym(label)
                for ln in hit_lines:
                    if ms <= ln <= me:
                        covered_hits.add(ln)
            class_len = ce - cs + 1
            if matched_methods and (class_len > 80 or not class_sym_hit):
                # Include class header + matched methods instead of dumping a huge class
                first_body_ln = _node_start_line(stmt.body[0]) if stmt.body else stmt.lineno + 1
                header_end = max(stmt.lineno, first_body_ln - 1)
                block_ranges.append((cs, header_end))
                for _, ms, me, _ in matched_methods:
                    block_ranges.extend(_bound_block_ranges(ms, me, hit_lines, max_file_lines, window_lines))
            else:
                for ln in hit_lines:
                    if cs <= ln <= ce:
                        covered_hits.add(ln)
                block_ranges.extend(_bound_block_ranges(cs, ce, hit_lines, max_file_lines, window_lines))

    uncovered_hits = sorted(hit_lines - covered_hits)
    for ln in uncovered_hits:
        block_ranges.append((max(1, ln - window_lines), min(len(lines), ln + window_lines)))

    if not block_ranges:
        return None, []

    all_ranges = [*import_ranges, *block_ranges]
    return _format_line_ranges(lines, all_ranges), matched_syms


def _extract_file_snippet(
    rel_path: str,
    text: str,
    symbols: Sequence[str],
    hit_lines: set[int],
    *,
    max_file_lines: int,
    window_lines: int,
) -> tuple[str, list[str], str] | None:
    """Return `(formatted_snippet, matched_symbols, mode_label)` for a single validated file."""
    lines = text.splitlines()
    if not lines:
        return None

    is_python = rel_path.lower().endswith(".py")
    if is_python and (symbols or hit_lines):
        snippet, matched = _extract_python_ast_snippet(
            text,
            lines,
            symbols,
            hit_lines,
            max_file_lines=max_file_lines,
            window_lines=window_lines,
        )
        if snippet is not None:
            return snippet, matched, f"AST-bounded ({len(lines)} lines total)"

    if hit_lines:
        ranges = [(ln - window_lines, ln + window_lines) for ln in sorted(hit_lines)]
        matched = [s for s in symbols if re.search(rf"\b{re.escape(s.split('.')[-1])}\b", text)]
        return _format_line_ranges(lines, ranges), matched, f"line-windowed ({len(lines)} lines total)"

    if len(lines) <= max_file_lines:
        matched = [s for s in symbols if re.search(rf"\b{re.escape(s.split('.')[-1])}\b", text)]
        return _format_line_ranges(lines, [(1, len(lines))]), matched, f"full ({len(lines)} lines)"

    # Large non-Python (or Python without AST match): try symbol-based line windowing before head+tail clip
    sym_ranges: list[tuple[int, int]] = []
    matched_syms: list[str] = []
    for sym in symbols:
        leaf = sym.split(".")[-1]
        pat = re.compile(rf"\b{re.escape(leaf)}\b")
        hits_for_sym = 0
        for idx, ln_text in enumerate(lines, start=1):
            if pat.search(ln_text):
                sym_ranges.append((idx - window_lines, idx + window_lines))
                if sym not in matched_syms:
                    matched_syms.append(sym)
                hits_for_sym += 1
                if hits_for_sym >= 2 or len(sym_ranges) >= 4:
                    break
        if len(sym_ranges) >= 4:
            break
    if sym_ranges:
        return _format_line_ranges(lines, sym_ranges), matched_syms, f"symbol-windowed ({len(lines)} lines total)"

    return _clip_head_tail(lines, max_file_lines), [], f"clipped ({len(lines)} lines total)"


def _scan_tracked_files_by_symbols(
    real_root: Path,
    tracked_files: Sequence[str],
    symbols: Sequence[str],
    exclude: set[str],
    *,
    git_ref: str | None = None,
    tracked_set: set[str] | None = None,
) -> list[str]:
    """Deterministically scan a bounded set of tracked source files matching top symbol identifiers."""
    if not symbols:
        return []
    leaf_syms = list(
        dict.fromkeys(
            s.split(".")[-1]
            for s in symbols[:10]
            if len(s.split(".")[-1]) > 3 and s.split(".")[-1].lower() not in _SYMBOL_STOPWORDS
        )
    )
    if not leaf_syms:
        return []
    def_pats = [
        (s, re.compile(rf"^\s*(?:async\s+def|def|class|function|fn|func|type|interface|struct|export\s+(?:async\s+)?(?:function|class|const))\s+{re.escape(s)}\b", re.MULTILINE))
        for s in leaf_syms
    ]
    use_pats = [(s, re.compile(rf"\b{re.escape(s)}\b")) for s in leaf_syms]

    candidates = [
        rel for rel in tracked_files
        if rel not in exclude and classify_file(rel) == "prod"
    ][:_MAX_SCAN_FILES]

    scored: list[tuple[int, str]] = []
    for rel in candidates:
        read_res = _read_source_text(
            real_root,
            rel,
            git_ref=git_ref,
            tracked_set=tracked_set,
            max_bytes=_MAX_SCAN_FILE_BYTES,
        )
        if read_res is None:
            continue
        _, content = read_res
        score = 0
        for _, dp in def_pats:
            if dp.search(content):
                score += 5
        for _, up in use_pats:
            if up.search(content):
                score += 1
        if score > 0:
            scored.append((score, rel))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return [rel for _, rel in scored[:_MAX_FALLBACK_FILES]]


def _extract_python_test_symbols(text: str) -> list[str]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    names: list[str] = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name.startswith("test"):
            names.append(stmt.name)
        elif isinstance(stmt, ast.ClassDef) and ("test" in stmt.name.lower() or any(
            isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name.startswith("test")
            for m in stmt.body
        )):
            methods = [
                m.name
                for m in stmt.body
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name.startswith("test")
            ]
            if methods:
                preview = ", ".join(methods[:5])
                suffix = f", +{len(methods) - 5} more" if len(methods) > 5 else ""
                names.append(f"{stmt.name}({preview}{suffix})")
            else:
                names.append(stmt.name)
        if len(names) >= _MAX_TEST_SYMBOLS_PER_FILE:
            break
    return names


def _discover_related_tests(
    real_root: Path,
    tracked_files: Sequence[str],
    source_files: Sequence[str],
    *,
    is_git_repo: bool = False,
    git_ref: str | None = None,
    tracked_set: set[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Find related test files matching source file stems and extract Python test symbols via AST."""
    stems: list[str] = []
    seen_stems: set[str] = set()
    for rel in source_files:
        if classify_file(rel) == "test":
            continue
        stem = Path(rel).stem.lower()
        if len(stem) >= 2 and stem not in _GENERIC_STEMS and stem not in seen_stems:
            seen_stems.add(stem)
            stems.append(stem)

    all_tests = [rel for rel in tracked_files if classify_file(rel) == "test"]
    matched: list[str] = []
    seen_tests: set[str] = set()

    def _validate_test_rel(rel_cand: str) -> str | None:
        if is_git_repo:
            return rel_cand if (tracked_set is None or rel_cand in tracked_set) and not _is_skipped_rel_path(rel_cand) else None
        res = _safe_resolve_file(real_root, rel_cand)
        return res[0] if res is not None else None

    for rel in all_tests:
        low_rel = rel.lower()
        base = os.path.basename(low_rel)
        base_stem = Path(base).stem
        hit = False
        for stem in stems:
            if (
                base.startswith(f"test_{stem}.")
                or base.startswith(f"test_{stem}_")
                or base.startswith(f"{stem}_test.")
                or base.startswith(f"{stem}.test.")
                or base.startswith(f"{stem}.spec.")
                or base_stem == f"test_{stem}"
                or base_stem == f"{stem}_test"
                or re.search(rf"(?:^|[/_.-]){re.escape(stem)}(?:[/_.-]|$)", low_rel)
            ):
                hit = True
                break
        if hit and rel not in seen_tests:
            valid = _validate_test_rel(rel)
            if valid is not None:
                seen_tests.add(valid)
                matched.append(valid)

    # Include directly referenced test files as well
    for rel in source_files:
        if classify_file(rel) == "test" and rel not in seen_tests:
            valid = _validate_test_rel(rel)
            if valid is not None:
                seen_tests.add(valid)
                matched.append(valid)

    # If no stem match found, surface up to 5 repo test files as a compact hint
    if not matched and all_tests:
        for rel in all_tests[:5]:
            valid = _validate_test_rel(rel)
            if valid is not None and valid not in seen_tests:
                seen_tests.add(valid)
                matched.append(valid)

    matched = sorted(matched)[:_MAX_RELATED_TESTS]
    lines: list[str] = []
    for rel in matched:
        if rel.lower().endswith(".py"):
            read_res = _read_source_text(real_root, rel, git_ref=git_ref, tracked_set=tracked_set)
            if read_res is None:
                continue
            syms = _extract_python_test_symbols(read_res[1])
            if syms:
                lines.append(f"- `{rel}`: {', '.join(syms)}")
                continue
        lines.append(f"- `{rel}`")
    return matched, lines


def _build_repo_contract_header(
    real_root: Path,
    brief: TaskBrief,
    *,
    is_git_repo: bool = False,
    git_ref: str | None = None,
    tracked_set: set[str] | None = None,
) -> str:
    """Build a compact repository contract header (strictly bounded)."""
    lines: list[str] = []
    contracts = brief.raw_metadata.get("repo_contracts")
    if isinstance(contracts, dict) and contracts:
        names = [k for k in sorted(contracts) if isinstance(k, str)]
        if names:
            lines.append(f"- Contract docs loaded: {', '.join(names)}")
    for manifest in ("pyproject.toml", "package.json", "Cargo.toml", "go.mod"):
        if is_git_repo and git_ref is None:
            break
        read_res = _read_source_text(real_root, manifest, git_ref=git_ref, tracked_set=tracked_set)
        if read_res is None:
            continue
        rel, content = read_res
        head_lines = [ln.strip() for ln in content.splitlines()[:15] if ln.strip()]
        summary_bits = [
            ln for ln in head_lines
            if any(k in ln.lower() for k in ("name", "requires-python", "pytest", "unittest", "scripts", "test", "module "))
        ][:4]
        if summary_bits:
            lines.append(f"- `{rel}`: " + " | ".join(summary_bits))
        else:
            lines.append(f"- `{rel}` present")
    if not lines:
        return ""
    block = "### Repo Contract Header\n" + "\n".join(lines)
    encoded = block.encode("utf-8")
    if len(encoded) > _MAX_CONTRACT_HEADER_BYTES:
        return encoded[: _MAX_CONTRACT_HEADER_BYTES - 20].decode("utf-8", errors="ignore").rstrip() + "\n[... truncated ...]"
    return block


def _utf8_truncate(text: str, max_bytes: int, marker: str = "") -> str:
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    marker_bytes = marker.encode("utf-8")
    if len(marker_bytes) >= max_bytes:
        return marker_bytes[:max_bytes].decode("utf-8", errors="ignore")
    budget = max_bytes - len(marker_bytes)
    prefix = raw[:budget].decode("utf-8", errors="ignore")
    # Prefer cutting at a newline if it doesn't discard too much
    nl = prefix.rfind("\n")
    if nl >= int(len(prefix) * 0.6):
        prefix = prefix[:nl]
    return prefix.rstrip() + marker


def hydrate_context(
    repo_root: Path | str,
    brief: TaskBrief,
    *,
    base_ref: str | None = None,
    max_bytes: int = DEFAULT_HYDRATE_MAX_BYTES,
    max_file_lines: int = DEFAULT_MAX_FILE_LINES,
    window_lines: int = DEFAULT_WINDOW_LINES,
) -> HydrationResult:
    """Deterministically extract bounded code windows, related test index, and repo header with 0 LLM calls.

    When `repo_root` is a git repository, reads tracked regular blobs strictly from `base_ref`
    (or `HEAD` if `base_ref` is None) via `git ls-tree` / `git show` so untracked/gitignored
    files and uncommitted dirty edits are never read.
    """
    if max_bytes <= 0:
        return HydrationResult(
            context_block="",
            files_included=[],
            symbols_matched=[],
            related_tests=[],
            bytes_total=0,
            truncated=False,
        )

    real_root = Path(repo_root).resolve()
    if not real_root.is_dir():
        return HydrationResult(
            context_block="",
            files_included=[],
            symbols_matched=[],
            related_tests=[],
            bytes_total=0,
            truncated=False,
        )

    is_git_repo, git_ref = _resolve_git_base_ref(real_root, base_ref)
    brief_texts = [brief.title, brief.repro_hint or "", brief.repro_cmd or "", brief.body]
    tracked_files = _list_repo_files(real_root, is_git_repo=is_git_repo, git_ref=git_ref)
    tracked_set = set(tracked_files)
    explicit_files, line_hits = _extract_paths_and_lines(
        brief_texts,
        real_root,
        tracked_files,
        is_git_repo=is_git_repo,
    )
    symbols = _extract_symbols(brief_texts)

    candidate_files = list(explicit_files)
    if not candidate_files or not any(classify_file(f) == "prod" for f in candidate_files):
        if not is_git_repo or git_ref is not None:
            extra = _scan_tracked_files_by_symbols(
                real_root,
                tracked_files,
                symbols,
                set(candidate_files),
                git_ref=git_ref,
                tracked_set=tracked_set,
            )
            candidate_files.extend(extra)

    related_tests, related_test_lines = _discover_related_tests(
        real_root,
        tracked_files,
        candidate_files,
        is_git_repo=is_git_repo,
        git_ref=git_ref,
        tracked_set=tracked_set,
    )
    contract_header = _build_repo_contract_header(
        real_root,
        brief,
        is_git_repo=is_git_repo,
        git_ref=git_ref,
        tracked_set=tracked_set,
    )

    file_sections: list[tuple[str, str, list[str]]] = []
    for rel in candidate_files:
        if is_git_repo and git_ref is None:
            break
        read_res = _read_source_text(real_root, rel, git_ref=git_ref, tracked_set=tracked_set)
        if read_res is None:
            continue
        norm_rel, content = read_res
        extracted = _extract_file_snippet(
            norm_rel,
            content,
            symbols,
            line_hits.get(norm_rel, set()),
            max_file_lines=max_file_lines,
            window_lines=window_lines,
        )
        if extracted is None:
            continue
        snippet, matched, mode_label = extracted
        section = f"#### `{norm_rel}` ({mode_label})\n```text\n{snippet}\n```"
        file_sections.append((norm_rel, section, matched))

    # Assemble within strict UTF-8 max_bytes cap
    trunc_marker = f"\n[... truncated at {max_bytes} bytes ...]"
    parts: list[str] = []
    used_bytes = 0
    truncated = False
    files_included: list[str] = []
    symbols_matched: list[str] = []
    seen_matched_syms: set[str] = set()

    def _try_append(block: str) -> bool:
        nonlocal used_bytes, truncated
        if not block:
            return True
        sep = "\n\n" if parts else ""
        addition = sep + block
        add_len = len(addition.encode("utf-8"))
        if used_bytes + add_len <= max_bytes:
            parts.append(block)
            used_bytes += add_len
            return True
        return False

    if contract_header:
        if not _try_append(contract_header):
            rem = max_bytes - used_bytes - (2 if parts else 0)
            if rem > 60:
                parts.append(_utf8_truncate(contract_header, rem, trunc_marker))
                used_bytes = len("\n\n".join(parts).encode("utf-8"))
            truncated = True

    if related_test_lines and not truncated:
        test_block = "### Related Test Files\n" + "\n".join(related_test_lines)
        if not _try_append(test_block):
            rem = max_bytes - used_bytes - (2 if parts else 0)
            if rem > 60:
                parts.append(_utf8_truncate(test_block, rem, trunc_marker))
                used_bytes = len("\n\n".join(parts).encode("utf-8"))
            truncated = True

    if file_sections and not truncated:
        code_header = "### Relevant Code Windows"
        if _try_append(code_header):
            for rel, section, matched in file_sections:
                if _try_append(section):
                    files_included.append(rel)
                    for s in matched:
                        if s not in seen_matched_syms:
                            seen_matched_syms.add(s)
                            symbols_matched.append(s)
                else:
                    rem = max_bytes - used_bytes - (2 if parts else 0)
                    if rem > len(trunc_marker.encode("utf-8")) + 80:
                        clipped = _utf8_truncate(section, rem, trunc_marker)
                        if clipped:
                            parts.append(clipped)
                            files_included.append(rel)
                            for s in matched:
                                if s not in seen_matched_syms:
                                    seen_matched_syms.add(s)
                                    symbols_matched.append(s)
                    elif parts:
                        # Append truncation notice within cap
                        combined_now = "\n\n".join(parts)
                        parts = [_utf8_truncate(combined_now + trunc_marker, max_bytes, trunc_marker)]
                    truncated = True
                    break
        else:
            truncated = True

    context_block = "\n\n".join(parts)
    if len(context_block.encode("utf-8")) > max_bytes:
        context_block = _utf8_truncate(context_block, max_bytes, trunc_marker)
        truncated = True
    bytes_total = len(context_block.encode("utf-8"))

    return HydrationResult(
        context_block=context_block,
        files_included=files_included,
        symbols_matched=symbols_matched,
        related_tests=related_tests,
        bytes_total=bytes_total,
        truncated=truncated,
    )
