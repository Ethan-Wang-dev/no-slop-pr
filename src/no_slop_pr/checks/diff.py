"""File classification, ignore matching, and hunk-count-aware unified diff parsing."""

from __future__ import annotations

from dataclasses import dataclass, field
import fnmatch
import os
import re

# ---------------------------------------------------------------------------
# File classification (excludes lockfiles & CI workflows from prod line budget)
# ---------------------------------------------------------------------------

LOCKFILES = frozenset(
    {
        "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "uv.lock", "cargo.lock",
        "go.sum", "poetry.lock", "gemfile.lock", "composer.lock", "bun.lock", "bun.lockb",
    }
)
_CI_WORKFLOW_RE = re.compile(r"^\.github/workflows/[^/]+\.ya?ml$", re.IGNORECASE)
_CHANGESET_RE = re.compile(r"^\.changeset/(?!readme\.md$)[^/]+\.md$", re.IGNORECASE)
_DOC_EXT_RE = re.compile(r"\.(?:md|mdx|rst|adoc|txt)$", re.IGNORECASE)
_DOC_DIR_RE = re.compile(r"(?:^|/)docs?/", re.IGNORECASE)
_TEST_FILE_RE = re.compile(r"(?:^|/)__tests__/|(?:\.|_)(?:test|spec)\.[^/.]+$|_test\.[^/.]+$|(?:^|/)test_[^/]+\.py$", re.IGNORECASE)
_TEST_DIR_RE = re.compile(r"(?:^|/)(?:tests?|__tests__|testdata)/|^(?:testing|spec)/", re.IGNORECASE)
_GENERATED_RE = re.compile(
    r"(?:"
    r"_pb2(?:_grpc)?\.py"
    r"|\.pb\.(?:go|cc|h|ts|js)"
    r"|\.(?:generated|gen)\.[^/]+"
    r"|\.(?:g|freezed)\.dart"
    r"|\.(?:designer|g)\.cs"
    r"|\.min\.(?:js|css)"
    r"|\.bundle\.js"
    r")$",
    re.IGNORECASE,
)


def classify_file(path: str) -> str:
    """Classify a path as `'test'`, `'doc'`, `'meta'` (lockfiles/CI/changesets), or `'prod'`."""
    norm = path.replace("\\", "/")
    base = os.path.basename(norm).lower()
    if base in LOCKFILES or _CI_WORKFLOW_RE.match(norm) or _CHANGESET_RE.match(norm):
        return "meta"
    if _TEST_FILE_RE.search(norm):
        return "test"
    if base == "cmakelists.txt" or (base.startswith("requirements") and base.endswith(".txt")):
        return "prod"
    test_m = _TEST_DIR_RE.search(norm)
    doc_dir_m = _DOC_DIR_RE.search(norm)
    if test_m and (doc_dir_m is None or test_m.start() < doc_dir_m.start()):
        return "test"
    if _DOC_EXT_RE.search(norm) or doc_dir_m:
        return "doc"
    return "prod"


def is_generated(path: str) -> bool:
    """Return True when the path alone marks a file as generated; content is never read."""
    return _GENERATED_RE.search(path) is not None


def is_ignored(path: str, ignore_paths: tuple[str, ...]) -> bool:
    norm = path.replace("\\", "/")
    return any(
        fnmatch.fnmatch(norm, p.replace("\\", "/")) or norm.startswith(p.replace("\\", "/").rstrip("/") + "/")
        for p in ignore_paths
    )


def renamed_out_of_tests(old_path: str, new_path: str) -> bool:
    old_n, new_n = old_path.replace("\\", "/"), new_path.replace("\\", "/")
    if _TEST_FILE_RE.search(old_n) and not _TEST_FILE_RE.search(new_n):
        return True
    return classify_file(old_n) == "test" and classify_file(new_n) != "test"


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
