"""Lean independent-review receipt verification (`no-slop-pr verify`)."""

from __future__ import annotations

from dataclasses import dataclass
import datetime
import json
import os
import re
from typing import Any

from no_slop_pr.checks import CheckResult, Finding, GateResult, err, run_check, warn
from no_slop_pr.config import Config
from no_slop_pr.git_ops import is_tracked_file, resolve_head_ref

VALID_VERDICTS = ("SHIP", "FIX", "DROP")
REQUIRED_RECEIPT_FIELDS = frozenset(
    {"head_sha", "verdict", "author_model", "reviewer_model", "checked_at", "niche_preconditions", "evidence_refs"}
)
OPTIONAL_RECEIPT_FIELDS = frozenset(
    {"existing_issue_url", "existing_issue_author", "repo", "review_source", "adapter", "summary", "caller_reachability", "failure_mode_hits", "findings"}
)
ALLOWED_RECEIPT_FIELDS = REQUIRED_RECEIPT_FIELDS | OPTIONAL_RECEIPT_FIELDS
REACHABILITY_VALUES = ("verified", "unverified", "unreachable")
PLACEHOLDER_MODEL_IDS = frozenset({"unspecified", "unknown", "", "none", "n/a", "na", "null"})

_HEX_SHA_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_CONTEXT_TAG_RE = re.compile(r"\[[^\]]*\]")
_DATE_SUFFIX_RE = re.compile(r"(?:-?\d{4}-\d{2}-\d{2}|-\d{8})$")
_BEDROCK_PREFIX_RE = re.compile(
    r"^(?:(?:us|eu|ap|global)\.)?(?:anthropic|openai|google|meta|mistral|deepseek|cohere|amazon)\."
)
_FAMILY_ALIASES: dict[str, str] = {
    "claude": "claude", "anthropic": "claude", "opus": "claude", "sonnet": "claude", "haiku": "claude", "fable": "claude",
    "gemini": "gemini", "gpt": "openai", "openai": "openai", "codex": "openai",
    "o1": "openai", "o3": "openai", "o4": "openai", "deepseek": "deepseek",
    "qwen": "qwen", "llama": "llama", "mistral": "mistral", "grok": "grok",
    "kimi": "kimi", "glm": "glm", "cohere": "cohere", "command": "cohere", "nova": "nova", "phi": "phi",
}


def receipt_template() -> dict[str, Any]:
    return {
        "head_sha": "<40-char SHA-1 or 64-char SHA-256 from git rev-parse HEAD>",
        "verdict": "SHIP",
        "author_model": "claude-opus-5",
        "reviewer_model": "gemini-2.5-pro",
        "checked_at": "2026-01-01T00:00:00Z",
        "niche_preconditions": [],
        "evidence_refs": ["pytest tests/test_example.py (failed on base, passes on HEAD)"],
        "repo": "",
        "existing_issue_url": "",
        "existing_issue_author": "",
    }


def normalize_model_id(name: str) -> str:
    """Normalize model ID: strip provider/Bedrock prefixes, `[...]` tags, and date suffixes."""
    cleaned = _CONTEXT_TAG_RE.sub("", name.strip().lower())
    if "/" in cleaned:
        cleaned = cleaned.rsplit("/", 1)[-1]
    cleaned = _BEDROCK_PREFIX_RE.sub("", cleaned)
    cleaned = re.sub(r"-+", "-", re.sub(r"[\s_]+", "-", cleaned)).strip("-")
    return _DATE_SUFFIX_RE.sub("", cleaned).strip("-")


def extract_model_family(name: str) -> str:
    """Map normalized model identifiers to a canonical family (e.g. opus/sonnet -> claude)."""
    norm = normalize_model_id(name)
    if not norm:
        return ""
    first = norm.split("-", 1)[0]
    if first in _FAMILY_ALIASES:
        return _FAMILY_ALIASES[first]
    for prefix, family in _FAMILY_ALIASES.items():
        if norm.startswith(prefix):
            return family
    return norm


def is_placeholder_model(name: Any) -> bool:
    """True for stand-in model ids such as "unspecified" or "n/a" (case-insensitive, stripped)."""
    return isinstance(name, str) and name.strip().lower() in PLACEHOLDER_MODEL_IDS


def _parse_iso_utc(raw: Any) -> tuple[datetime.datetime | None, str | None]:
    if not isinstance(raw, str) or not raw.strip():
        return None, "checked_at must be a non-empty ISO-8601 UTC timestamp"
    val = raw.strip()
    if val.endswith(("Z", "z")):
        val = val[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(val)
    except ValueError as exc:
        return None, f"Invalid ISO-8601 timestamp {raw!r}: {exc}"
    if dt.tzinfo is None:
        return None, f"Timestamp {raw!r} must include a timezone offset or trailing 'Z'"
    return dt.astimezone(datetime.timezone.utc), None


def _evaluate_issue_link(
    issue_url: str, issue_author: str, repo_slug: str, pr_author: str | None
) -> tuple[bool, str | None, str | None]:
    """Validate GitHub issue URL against required `repo` and check self-declared third-party author."""
    url, author, slug = issue_url.strip(), issue_author.strip(), repo_slug.strip()
    if not url:
        return False, None, None
    if not slug or not _REPO_SLUG_RE.match(slug):
        return False, "existing_issue_url requires a valid 'repo' field (owner/repo) in the receipt", None
    if not re.match(rf"^https://github\.com/{re.escape(slug)}/issues/\d+$", url, re.IGNORECASE):
        return False, f"existing_issue_url ({url!r}) must match https://github.com/{slug}/issues/<number>", None
    if not author:
        return False, None, "existing_issue_author is empty"
    disallowed = {"self", "me"} | ({pr_author.strip().lower().lstrip("@")} if pr_author else set())
    if author.lower().lstrip("@") in disallowed:
        return False, None, f"existing_issue_author ({author!r}) is not a third-party reporter"
    return True, None, None


@dataclass
class VerifyResult(GateResult):
    receipt_path: str = ""
    check_result: CheckResult | None = None
    verdict_in_receipt: str | None = None
    author_model: str | None = None
    reviewer_model: str | None = None
    niche_preconditions_count: int | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            **self._base_dict(),
            "receipt_path": self.receipt_path,
            "receipt_verdict": self.verdict_in_receipt,
            "author_model": self.author_model,
            "reviewer_model": self.reviewer_model,
            "niche_preconditions_count": self.niche_preconditions_count,
        }
        if self.check_result is not None:
            payload["check"] = self.check_result.to_dict()
        return payload


def verify_receipt(
    repo_root: str,
    receipt_path: str,
    config: Config,
    *,
    base_ref: str | None = None,
    head_ref: str | None = None,
    draft_paths: list[str] | None = None,
    pr_author: str | None = None,
    fake_timers: bool = False,
    allow_dirty: bool = False,
    skip_check: bool = False,
    explicit_config: bool = False,
    now_override: datetime.datetime | None = None,
) -> VerifyResult:
    """Verify an independent-review receipt against live HEAD and objective checks."""
    now = now_override or datetime.datetime.now(datetime.timezone.utc)
    live_head, branch = resolve_head_ref(repo_root, head_ref)
    findings: list[Finding] = []
    res = VerifyResult(config.profile, branch, live_head, findings, receipt_path)

    if is_tracked_file(repo_root, receipt_path):
        err(findings, "RECEIPT_TRACKED_IN_GIT", "Receipt file is tracked in git; keep receipts outside git", receipt_path)
    if not os.path.isfile(receipt_path):
        err(findings, "RECEIPT_MISSING", f"Receipt file not found: {receipt_path}", receipt_path)
        return res
    try:
        with open(receipt_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        err(findings, "RECEIPT_JSON_ERROR", f"Failed to parse receipt JSON: {exc}", receipt_path)
        return res
    if not isinstance(raw, dict):
        err(findings, "RECEIPT_SCHEMA_ERROR", "Receipt JSON root must be an object", receipt_path)
        return res

    if unknown := sorted(set(raw) - ALLOWED_RECEIPT_FIELDS):
        err(findings, "UNKNOWN_RECEIPT_FIELDS", f"Unknown receipt field(s): {', '.join(unknown)}", receipt_path)
    if missing := sorted(REQUIRED_RECEIPT_FIELDS - set(raw)):
        err(findings, "MISSING_RECEIPT_FIELDS", f"Missing required receipt field(s): {', '.join(missing)}", receipt_path)

    rec_head = raw.get("head_sha")
    if not isinstance(rec_head, str) or not _HEX_SHA_RE.match(rec_head.strip()):
        err(findings, "INVALID_HEAD_SHA", f"head_sha must be a 40-char SHA-1 or 64-char SHA-256 hex string, got {rec_head!r}", receipt_path)
    elif rec_head.strip().lower() != live_head.lower():
        err(findings, "HEAD_SHA_MISMATCH", f"Receipt head_sha ({rec_head.strip()[:12]}) != live HEAD ({live_head[:12]})", receipt_path)

    verdict = raw.get("verdict")
    res.verdict_in_receipt = verdict if isinstance(verdict, str) else None
    if verdict == "DROP":
        err(findings, "VERDICT_DROP", "Reviewer verdict is DROP; do not push or open a PR", receipt_path)
    elif verdict == "FIX":
        err(findings, "VERDICT_FIX", "Reviewer verdict is FIX; address review issues and re-review", receipt_path)
    elif verdict != "SHIP":
        err(findings, "INVALID_VERDICT", f"verdict must be one of {VALID_VERDICTS}, got {verdict!r}", receipt_path)

    reach, hits = raw.get("caller_reachability"), raw.get("failure_mode_hits")
    if "caller_reachability" in raw and reach not in REACHABILITY_VALUES:
        err(findings, "INVALID_CALLER_REACHABILITY", f"caller_reachability must be one of {REACHABILITY_VALUES}, got {reach!r}", receipt_path)
    elif reach == "unverified":
        warn(findings, "CALLER_REACHABILITY_UNVERIFIED", "Reviewer could not verify that a real caller reaches the changed code", receipt_path)
    if verdict == "SHIP" and reach == "unreachable":
        err(findings, "UNREACHABLE_SHIP_CONTRADICTION", "verdict SHIP contradicts caller_reachability 'unreachable'", receipt_path)
    if verdict == "SHIP" and isinstance(hits, list) and "correctness_bug" in hits:
        err(findings, "BUG_HIT_SHIP_CONTRADICTION", "verdict SHIP contradicts failure_mode_hits containing 'correctness_bug'", receipt_path)

    author_m, reviewer_m = raw.get("author_model"), raw.get("reviewer_model")
    res.author_model = author_m if isinstance(author_m, str) else None
    res.reviewer_model = reviewer_m if isinstance(reviewer_m, str) else None
    author_ok, reviewer_ok = isinstance(author_m, str) and bool(author_m.strip()), isinstance(reviewer_m, str) and bool(reviewer_m.strip())
    if not author_ok:
        err(findings, "INVALID_AUTHOR_MODEL", "author_model must be a non-empty string", receipt_path)
    if not reviewer_ok:
        err(findings, "INVALID_REVIEWER_MODEL", "reviewer_model must be a non-empty string", receipt_path)
    distinct, real_ids = config.verify.require_distinct_reviewer_model, author_ok and reviewer_ok
    for code, key, val, ok in (("MISSING_AUTHOR_MODEL", "author_model", author_m, author_ok), ("MISSING_REVIEWER_MODEL", "reviewer_model", reviewer_m, reviewer_ok)):
        if distinct and ok and is_placeholder_model(val):
            err(findings, code, f"{key} {val!r} is a placeholder; the distinct reviewer-model check needs a real model id", receipt_path)
            real_ids = False
    if distinct and real_ids:
        if normalize_model_id(author_m) == normalize_model_id(reviewer_m):
            err(findings, "SAME_REVIEWER_MODEL", f"reviewer_model ({reviewer_m!r}) matches author_model ({author_m!r})", receipt_path)
        elif (fam_a := extract_model_family(author_m)) and fam_a == extract_model_family(reviewer_m):
            err(findings, "SAME_REVIEWER_MODEL_FAMILY", f"reviewer_model ({reviewer_m!r}) shares family {fam_a!r} with author_model ({author_m!r})", receipt_path)

    checked_at, ts_err = _parse_iso_utc(raw.get("checked_at"))
    if ts_err:
        err(findings, "INVALID_TIMESTAMP", ts_err, receipt_path)
    elif checked_at is not None:
        age = (now - checked_at).total_seconds()
        if age > config.verify.max_receipt_age_hours * 3600.0:
            err(findings, "STALE_RECEIPT", f"Receipt is {age / 3600.0:.1f}h old (max {config.verify.max_receipt_age_hours:g}h)", receipt_path)
        elif age < -300.0:
            err(findings, "FUTURE_TIMESTAMP", "Receipt checked_at is more than 5 minutes in the future", receipt_path)

    issue_url, issue_author, repo_slug = raw.get("existing_issue_url") or "", raw.get("existing_issue_author") or "", raw.get("repo") or ""
    non_third_reason: str | None = None
    if not all(isinstance(v, str) for v in (issue_url, issue_author, repo_slug)):
        err(findings, "INVALID_ISSUE_FIELDS", "existing_issue_url, existing_issue_author, and repo must be strings", receipt_path)
        has_issue = False
    else:
        has_issue, issue_err, non_third_reason = _evaluate_issue_link(issue_url, issue_author, repo_slug, pr_author)
        if issue_err:
            err(findings, "INVALID_EXISTING_ISSUE", issue_err, receipt_path)

    niche = raw.get("niche_preconditions")
    if not isinstance(niche, list) or not all(isinstance(x, str) for x in niche):
        err(findings, "INVALID_NICHE_PRECONDITIONS", "niche_preconditions must be a list of strings", receipt_path)
    else:
        clean_niche = [x.strip() for x in niche if x.strip()]
        res.niche_preconditions_count = len(clean_niche)
        cap = config.verify.max_niche_preconditions_without_issue
        if len(clean_niche) > cap and not has_issue:
            note = f" ({non_third_reason})" if non_third_reason else ""
            err(findings, "COLD_PATH_PRECONDITIONS", f"{len(clean_niche)} preconditions exceed cap {cap} without third-party GitHub issue{note}", receipt_path)

    ev = raw.get("evidence_refs")
    if not isinstance(ev, list) or not all(isinstance(x, str) for x in ev) or not any(x.strip() for x in ev):
        err(findings, "MISSING_EVIDENCE_REFS", "evidence_refs must contain at least one non-empty string", receipt_path)

    if not skip_check:
        chk = run_check(
            repo_root, config, base_ref=base_ref, head_ref=head_ref, draft_paths=draft_paths,
            fake_timers=fake_timers, allow_dirty=allow_dirty, explicit_config=explicit_config,
        )
        res.check_result = chk
        findings.extend(chk.findings)
    return res
