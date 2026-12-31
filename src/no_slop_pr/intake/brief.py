"""Local TaskBrief loader for `.md` and `.json` task files (Layer 1)."""

from __future__ import annotations

import json
import os
import re
from typing import Any

from no_slop_pr.intake.github import parse_github_issue_url, read_repo_contracts
from no_slop_pr.intake.sanitize import sanitize_untrusted_text
from no_slop_pr.models import VALID_TRUST_LEVELS, IntakeError, TaskBrief

_KNOWN_FRONTMATTER_SCALARS = frozenset(
    {"title", "issue_url", "issue_author", "repro_hint", "repro_cmd", "test_cmd", "trust"}
)
_RESERVED_METADATA_KEYS = frozenset(
    {
        "maintainer_endorsed",
        "author_association",
        "comment_author_associations",
        "repo_contracts",
        "sanitization_notes",
    }
)
_HEADING_RE = re.compile(r"^\s*#\s+(.+?)\s*$")
_KEY_VAL_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*)$")


def _unquote(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


def _parse_inline_str_list(raw: str) -> list[str]:
    inner = raw.strip()
    if not (inner.startswith("[") and inner.endswith("]")):
        raise IntakeError(f"Invalid inline list in frontmatter: {raw!r}")
    inner = inner[1:-1].strip()
    if not inner:
        return []
    return [_unquote(part) for part in inner.split(",") if part.strip()]


def _parse_markdown_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, normalized

    end_idx: int | None = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return {}, normalized

    meta: dict[str, Any] = {}
    current_list_key: str | None = None
    for line_no, raw_line in enumerate(lines[1:end_idx], start=2):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and current_list_key is not None:
            meta[current_list_key].append(_unquote(stripped[2:]))
            continue
        current_list_key = None
        m = _KEY_VAL_RE.match(stripped)
        if not m:
            raise IntakeError(f"Brief frontmatter line {line_no}: expected 'key: value', got {raw_line!r}")
        key, val_raw = m.group(1), m.group(2).strip()
        if key == "constraints":
            if not val_raw:
                meta[key] = []
                current_list_key = key
            elif val_raw.startswith("["):
                meta[key] = _parse_inline_str_list(val_raw)
            else:
                meta[key] = [_unquote(val_raw)]
        else:
            meta[key] = _unquote(val_raw) if val_raw else None

    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    return meta, body


def _validate_optional_str(data: dict[str, Any], key: str) -> str | None:
    val = data.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise IntakeError(f"Brief field {key!r} must be a string")
    cleaned = val.strip()
    return cleaned if cleaned else None


def _finalize_brief(
    *,
    title: str,
    body: str,
    trust: str,
    issue_url: str | None,
    issue_author: str | None,
    repro_hint: str | None,
    repro_cmd: str | None,
    test_cmd: str | None,
    constraints: list[str],
    raw_metadata: dict[str, Any],
    repo_root: str | None,
) -> TaskBrief:
    if trust not in VALID_TRUST_LEVELS:
        raise IntakeError(f"Brief field 'trust' must be one of {VALID_TRUST_LEVELS}, got {trust!r}")
    if issue_url is not None:
        parse_github_issue_url(issue_url)

    notes: list[str] = []
    if trust == "untrusted":
        title, t_notes = sanitize_untrusted_text(title)
        notes.extend(f"title: {n}" for n in t_notes)
        body, b_notes = sanitize_untrusted_text(body)
        notes.extend(f"body: {n}" for n in b_notes)
        if repro_hint is not None:
            repro_hint, r_notes = sanitize_untrusted_text(repro_hint)
            notes.extend(f"repro_hint: {n}" for n in r_notes)
        sanitized_constraints: list[str] = []
        for idx, item in enumerate(constraints, start=1):
            clean_c, c_notes = sanitize_untrusted_text(item)
            notes.extend(f"constraint#{idx}: {n}" for n in c_notes)
            clean_c = clean_c.strip()
            if clean_c:
                sanitized_constraints.append(clean_c)
        constraints = sanitized_constraints
    else:
        title = title.replace("\r\n", "\n").replace("\r", "\n")
        body = body.replace("\r\n", "\n").replace("\r", "\n")
        if repro_hint is not None:
            repro_hint = repro_hint.replace("\r\n", "\n").replace("\r", "\n")
        constraints = [c.replace("\r\n", "\n").replace("\r", "\n").strip() for c in constraints if c.strip()]

    title = title.strip()
    body = body.strip()
    if not title:
        raise IntakeError("Brief title must be a non-empty string")
    if not body:
        raise IntakeError("Brief body must be a non-empty string")

    meta = {k: v for k, v in raw_metadata.items() if k not in _RESERVED_METADATA_KEYS}
    if notes:
        meta["sanitization_notes"] = notes
    if repo_root is not None:
        meta["repo_contracts"] = read_repo_contracts(repo_root)

    return TaskBrief(
        source="brief",
        trust=trust,
        title=title,
        body=body,
        issue_url=issue_url,
        issue_author=issue_author,
        repro_hint=repro_hint,
        test_cmd=test_cmd,
        repro_cmd=repro_cmd,
        constraints=constraints,
        raw_metadata=meta,
    )


def load_brief_file(path: str, *, repo_root: str | None = None) -> TaskBrief:
    """Load and validate a local `.json` or `.md` TaskBrief file."""
    if not os.path.isfile(path):
        raise IntakeError(f"Brief file not found: {path}")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            raw_text = fh.read()
    except OSError as exc:
        raise IntakeError(f"Unable to read brief file {path}: {exc}") from exc

    ext = os.path.splitext(path)[1].lower()
    if ext == ".json":
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise IntakeError(f"Invalid JSON in brief file {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise IntakeError(f"JSON brief {path} must contain an object at root")
        title = data.get("title")
        body = data.get("body")
        if not isinstance(title, str) or not title.strip():
            raise IntakeError(f"JSON brief {path} requires a non-empty string 'title'")
        if not isinstance(body, str) or not body.strip():
            raise IntakeError(f"JSON brief {path} requires a non-empty string 'body'")
        trust_raw = data.get("trust", "trusted")
        if not isinstance(trust_raw, str):
            raise IntakeError(f"JSON brief {path}: 'trust' must be a string")
        constraints_raw = data.get("constraints", [])
        if not isinstance(constraints_raw, list) or not all(isinstance(x, str) for x in constraints_raw):
            raise IntakeError(f"JSON brief {path}: 'constraints' must be a list of strings")
        extra_meta = data.get("raw_metadata", {})
        if not isinstance(extra_meta, dict):
            raise IntakeError(f"JSON brief {path}: 'raw_metadata' must be an object")
        return _finalize_brief(
            title=title,
            body=body,
            trust=trust_raw.strip(),
            issue_url=_validate_optional_str(data, "issue_url"),
            issue_author=_validate_optional_str(data, "issue_author"),
            repro_hint=_validate_optional_str(data, "repro_hint"),
            repro_cmd=_validate_optional_str(data, "repro_cmd"),
            test_cmd=_validate_optional_str(data, "test_cmd"),
            constraints=[c.strip() for c in constraints_raw if c.strip()],
            raw_metadata={**extra_meta, "brief_path": os.path.abspath(path)},
            repo_root=repo_root,
        )

    fm, rest = _parse_markdown_frontmatter(raw_text)
    title = _validate_optional_str(fm, "title")
    body_lines = rest.split("\n")
    if title is None:
        for idx, line in enumerate(body_lines):
            if not line.strip():
                continue
            hm = _HEADING_RE.match(line)
            if hm:
                title = hm.group(1).strip()
                body_lines = body_lines[:idx] + body_lines[idx + 1 :]
            break
    if not title:
        title = os.path.splitext(os.path.basename(path))[0] or "Untitled task"
    body = "\n".join(body_lines).strip()
    if not body:
        raise IntakeError(f"Markdown brief {path} has an empty body")

    trust_raw = _validate_optional_str(fm, "trust") or "trusted"
    constraints = fm.get("constraints", [])
    if not isinstance(constraints, list) or not all(isinstance(x, str) for x in constraints):
        raise IntakeError(f"Markdown brief {path}: 'constraints' must be a list of strings")
    extra_fm = {k: v for k, v in fm.items() if k not in _KNOWN_FRONTMATTER_SCALARS and k != "constraints"}
    return _finalize_brief(
        title=title,
        body=body,
        trust=trust_raw,
        issue_url=_validate_optional_str(fm, "issue_url"),
        issue_author=_validate_optional_str(fm, "issue_author"),
        repro_hint=_validate_optional_str(fm, "repro_hint"),
        repro_cmd=_validate_optional_str(fm, "repro_cmd"),
        test_cmd=_validate_optional_str(fm, "test_cmd"),
        constraints=[c.strip() for c in constraints if c.strip()],
        raw_metadata={**extra_fm, "brief_path": os.path.abspath(path)},
        repo_root=repo_root,
    )
