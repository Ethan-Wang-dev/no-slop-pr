"""Lean independent-review receipt verification (`no-slop-pr verify`)."""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime
import json
import os
import re
from typing import Any
from urllib.parse import urlparse

from no_slop_pr.checks import CheckResult, Finding, run_check
from no_slop_pr.config import Config
from no_slop_pr.git_ops import get_current_branch, get_head_sha, is_tracked_file

VALID_VERDICTS = ("SHIP", "FIX", "DROP")

REQUIRED_RECEIPT_FIELDS = frozenset(
    {
        "head_sha",
        "verdict",
        "author_model",
        "reviewer_model",
        "checked_at",
        "niche_preconditions",
        "evidence_refs",
    }
)

OPTIONAL_RECEIPT_FIELDS = frozenset(
    {
        "existing_issue_url",
        "existing_issue_author",
        "repo",
        "draft_files",
        "author_session_id",
        "reviewer_session_id",
    }
)

ALLOWED_RECEIPT_FIELDS = REQUIRED_RECEIPT_FIELDS | OPTIONAL_RECEIPT_FIELDS

_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_MODEL_FAMILY_ALIASES: dict[str, str] = {
    "claude": "claude",
    "anthropic": "claude",
    "gemini": "gemini",
    "gpt": "openai",
    "openai": "openai",
    "o1": "openai",
    "o3": "openai",
    "o4": "openai",
    "codex": "openai",
    "deepseek": "deepseek",
    "qwen": "qwen",
    "llama": "llama",
    "mistral": "mistral",
    "grok": "grok",
    "kimi": "kimi",
    "glm": "glm",
}


def receipt_template() -> dict[str, Any]:
    """Return the slim v0.1 independent-review receipt template."""
    return {
        "head_sha": "<40-char git rev-parse HEAD>",
        "verdict": "SHIP",
        "author_model": "model-a",
        "reviewer_model": "model-b",
        "checked_at": "2026-01-01T00:00:00Z",
        "niche_preconditions": [],
        "evidence_refs": [
            "unit test: pytest tests/test_example.py (failed before fix, passed after)"
        ],
        "existing_issue_url": "",
        "existing_issue_author": "",
    }


def normalize_model_id(name: str) -> str:
    """Normalize a model identifier (case-insensitive, strip provider prefix)."""
    cleaned = name.strip().lower()
    if "/" in cleaned:
        cleaned = cleaned.rsplit("/", 1)[-1]
    cleaned = re.sub(r"[\s_]+", "-", cleaned)
    cleaned = re.sub(r"-+", "-", cleaned).strip("-")
    return cleaned


def extract_model_family(name: str) -> str:
    """Extract a canonical model family token for optional cross-family checks."""
    norm = normalize_model_id(name)
    if not norm:
        return ""
    first_token = norm.split("-", 1)[0]
    if first_token in _MODEL_FAMILY_ALIASES:
        return _MODEL_FAMILY_ALIASES[first_token]
    for prefix, family in _MODEL_FAMILY_ALIASES.items():
        if norm.startswith(prefix):
            return family
    return first_token


def _parse_iso_utc(raw: Any) -> tuple[datetime.datetime | None, str | None]:
    if not isinstance(raw, str) or not raw.strip():
        return None, "checked_at must be a non-empty ISO-8601 UTC timestamp string"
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


def _evaluate_existing_issue(
    issue_url: str,
    issue_author: str,
    receipt_repo: str,
    pr_author: str | None,
) -> tuple[bool, str | None, str | None]:
    """Validate an optional issue link and check whether it proves third-party demand.

    Returns `(is_third_party, format_error, non_third_party_reason)`.
    """
    url = issue_url.strip()
    author = issue_author.strip()
    if not url:
        return False, None, None

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.path.strip("/"):
        return False, f"existing_issue_url is not a valid HTTP(S) URL: {url!r}", None

    if receipt_repo and parsed.netloc.lower() == "github.com":
        expected_prefix = f"/{receipt_repo.strip().lower()}/"
        if not parsed.path.lower().startswith(expected_prefix):
            return (
                False,
                f"existing_issue_url ({url}) does not belong to repo {receipt_repo!r}",
                None,
            )

    if not author:
        return (
            False,
            None,
            "existing_issue_author is empty (cannot confirm a third-party reporter)",
        )

    low_author = author.lower().lstrip("@")
    disallowed = {"self", "me"}
    if pr_author:
        disallowed.add(pr_author.strip().lower().lstrip("@"))
    if low_author in disallowed:
        return (
            False,
            None,
            f"existing_issue_author ({author!r}) is not a third-party reporter",
        )

    return True, None, None


@dataclass
class VerifyResult:
    profile: str
    head_sha: str
    branch: str
    receipt_path: str
    findings: list[Finding] = field(default_factory=list)
    check_result: CheckResult | None = None
    verdict_in_receipt: str | None = None
    author_model: str | None = None
    reviewer_model: str | None = None
    niche_preconditions_count: int | None = None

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
        payload: dict[str, Any] = {
            "verdict": "PASS" if self.passed else "FAIL",
            "profile": self.profile,
            "branch": self.branch,
            "head_sha": self.head_sha,
            "receipt_path": self.receipt_path,
            "receipt_verdict": self.verdict_in_receipt,
            "author_model": self.author_model,
            "reviewer_model": self.reviewer_model,
            "niche_preconditions_count": self.niche_preconditions_count,
            "error_count": len(self.errors),
            "warning_count": len(self.warnings),
            "findings": [f.to_dict() for f in self.findings],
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
    draft_paths: list[str] | None = None,
    pr_author: str | None = None,
    fake_timers: bool = False,
    allow_dirty: bool = False,
    skip_check: bool = False,
    now_override: datetime.datetime | None = None,
) -> VerifyResult:
    """Verify an independent-review receipt against live git state and policy."""
    now = now_override or datetime.datetime.now(datetime.timezone.utc)
    live_head = get_head_sha(repo_root)
    branch = get_current_branch(repo_root)
    findings: list[Finding] = []

    result = VerifyResult(
        profile=config.profile,
        head_sha=live_head,
        branch=branch,
        receipt_path=receipt_path,
        findings=findings,
    )

    # 1. Receipt must exist and must NOT be tracked inside the git repo
    if is_tracked_file(repo_root, receipt_path):
        findings.append(
            Finding(
                code="RECEIPT_TRACKED_IN_GIT",
                severity="error",
                message="Receipt file is tracked in git; keep review receipts outside git history",
                file=receipt_path,
            )
        )

    if not os.path.isfile(receipt_path):
        findings.append(
            Finding(
                code="RECEIPT_MISSING",
                severity="error",
                message=f"Receipt file not found: {receipt_path}",
                file=receipt_path,
            )
        )
        return result

    try:
        with open(receipt_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        findings.append(
            Finding(
                code="RECEIPT_JSON_ERROR",
                severity="error",
                message=f"Failed to parse receipt JSON: {exc}",
                file=receipt_path,
            )
        )
        return result

    if not isinstance(raw, dict):
        findings.append(
            Finding(
                code="RECEIPT_SCHEMA_ERROR",
                severity="error",
                message="Receipt JSON root must be an object",
                file=receipt_path,
            )
        )
        return result

    # 2. Schema validation (unknown & missing required fields)
    unknown = sorted(set(raw.keys()) - ALLOWED_RECEIPT_FIELDS)
    if unknown:
        findings.append(
            Finding(
                code="UNKNOWN_RECEIPT_FIELDS",
                severity="error",
                message=f"Unknown receipt field(s): {', '.join(unknown)}",
                file=receipt_path,
            )
        )

    missing = sorted(REQUIRED_RECEIPT_FIELDS - set(raw.keys()))
    if missing:
        findings.append(
            Finding(
                code="MISSING_RECEIPT_FIELDS",
                severity="error",
                message=f"Missing required receipt field(s): {', '.join(missing)}",
                file=receipt_path,
            )
        )

    # 3. Exact HEAD SHA binding
    rec_head = raw.get("head_sha")
    if not isinstance(rec_head, str) or not _HEX_SHA_RE.match(rec_head.strip()):
        findings.append(
            Finding(
                code="INVALID_HEAD_SHA",
                severity="error",
                message=f"head_sha must be a 40-char git commit SHA, got {rec_head!r}",
                file=receipt_path,
            )
        )
    elif rec_head.strip().lower() != live_head.lower():
        findings.append(
            Finding(
                code="HEAD_SHA_MISMATCH",
                severity="error",
                message=(
                    f"Receipt head_sha ({rec_head.strip()[:12]}) does not match live HEAD "
                    f"({live_head[:12]}); re-review after any commit"
                ),
                file=receipt_path,
            )
        )

    # 4. Tri-state verdict enforcement
    verdict = raw.get("verdict")
    result.verdict_in_receipt = verdict if isinstance(verdict, str) else None
    if verdict == "DROP":
        findings.append(
            Finding(
                code="VERDICT_DROP",
                severity="error",
                message="Reviewer verdict is DROP; do not push or open a PR",
                file=receipt_path,
            )
        )
    elif verdict == "FIX":
        findings.append(
            Finding(
                code="VERDICT_FIX",
                severity="error",
                message="Reviewer verdict is FIX; address review issues and re-review before pushing",
                file=receipt_path,
            )
        )
    elif verdict != "SHIP":
        findings.append(
            Finding(
                code="INVALID_VERDICT",
                severity="error",
                message=f"verdict must be one of {VALID_VERDICTS}, got {verdict!r}",
                file=receipt_path,
            )
        )

    # 5. Distinct author vs reviewer model check
    author_model = raw.get("author_model")
    reviewer_model = raw.get("reviewer_model")
    result.author_model = author_model if isinstance(author_model, str) else None
    result.reviewer_model = reviewer_model if isinstance(reviewer_model, str) else None

    if not isinstance(author_model, str) or not author_model.strip():
        findings.append(
            Finding(
                code="INVALID_AUTHOR_MODEL",
                severity="error",
                message="author_model must be a non-empty string",
                file=receipt_path,
            )
        )
    if not isinstance(reviewer_model, str) or not reviewer_model.strip():
        findings.append(
            Finding(
                code="INVALID_REVIEWER_MODEL",
                severity="error",
                message="reviewer_model must be a non-empty string",
                file=receipt_path,
            )
        )
    if (
        config.verify.require_distinct_reviewer_model
        and isinstance(author_model, str)
        and isinstance(reviewer_model, str)
        and author_model.strip()
        and reviewer_model.strip()
    ):
        norm_a = normalize_model_id(author_model)
        norm_r = normalize_model_id(reviewer_model)
        if norm_a == norm_r:
            findings.append(
                Finding(
                    code="SAME_REVIEWER_MODEL",
                    severity="error",
                    message=(
                        f"reviewer_model ({reviewer_model!r}) must differ from "
                        f"author_model ({author_model!r})"
                    ),
                    file=receipt_path,
                )
            )
        elif config.verify.normalize_model_family:
            fam_a = extract_model_family(author_model)
            fam_r = extract_model_family(reviewer_model)
            if fam_a and fam_a == fam_r:
                findings.append(
                    Finding(
                        code="SAME_REVIEWER_MODEL_FAMILY",
                        severity="error",
                        message=(
                            f"reviewer_model ({reviewer_model!r}) shares model family {fam_a!r} "
                            f"with author_model ({author_model!r})"
                        ),
                        file=receipt_path,
                    )
                )

    # 6. Receipt freshness check
    checked_at, ts_err = _parse_iso_utc(raw.get("checked_at"))
    if ts_err is not None:
        findings.append(
            Finding(
                code="INVALID_TIMESTAMP",
                severity="error",
                message=ts_err,
                file=receipt_path,
            )
        )
    elif checked_at is not None:
        age_sec = (now - checked_at).total_seconds()
        max_sec = config.verify.max_receipt_age_hours * 3600.0
        if age_sec > max_sec:
            findings.append(
                Finding(
                    code="STALE_RECEIPT",
                    severity="error",
                    message=(
                        f"Receipt checked_at is {age_sec / 3600.0:.1f}h old "
                        f"(max {config.verify.max_receipt_age_hours:g}h)"
                    ),
                    file=receipt_path,
                )
            )
        elif age_sec < -300.0:
            findings.append(
                Finding(
                    code="FUTURE_TIMESTAMP",
                    severity="error",
                    message="Receipt checked_at is more than 5 minutes in the future",
                    file=receipt_path,
                )
            )

    # 7. Cold-path niche precondition cap
    issue_url = raw.get("existing_issue_url", "")
    issue_author = raw.get("existing_issue_author", "")
    receipt_repo = raw.get("repo", "")
    if issue_url is None:
        issue_url = ""
    if issue_author is None:
        issue_author = ""
    if receipt_repo is None:
        receipt_repo = ""

    non_third_party_reason: str | None = None
    if not isinstance(issue_url, str) or not isinstance(issue_author, str) or not isinstance(receipt_repo, str):
        findings.append(
            Finding(
                code="INVALID_ISSUE_FIELDS",
                severity="error",
                message="existing_issue_url, existing_issue_author, and repo must be strings",
                file=receipt_path,
            )
        )
        has_third_party_issue = False
    else:
        has_third_party_issue, issue_err, non_third_party_reason = _evaluate_existing_issue(
            issue_url, issue_author, receipt_repo, pr_author
        )
        if issue_err is not None:
            findings.append(
                Finding(
                    code="INVALID_EXISTING_ISSUE",
                    severity="error",
                    message=issue_err,
                    file=receipt_path,
                )
            )

    niche = raw.get("niche_preconditions")
    if not isinstance(niche, list) or not all(isinstance(x, str) for x in niche):
        findings.append(
            Finding(
                code="INVALID_NICHE_PRECONDITIONS",
                severity="error",
                message="niche_preconditions must be a list of strings",
                file=receipt_path,
            )
        )
    else:
        clean_niche = [x.strip() for x in niche if x.strip()]
        result.niche_preconditions_count = len(clean_niche)
        cap = config.verify.max_niche_preconditions_without_issue
        if len(clean_niche) > cap and not has_third_party_issue:
            suffix = f" ({non_third_party_reason})" if non_third_party_reason else ""
            findings.append(
                Finding(
                    code="COLD_PATH_PRECONDITIONS",
                    severity="error",
                    message=(
                        f"{len(clean_niche)} non-default preconditions ({clean_niche}) exceed "
                        f"cap of {cap} without a third-party existing_issue_url{suffix}"
                    ),
                    file=receipt_path,
                )
            )

    # 8. Concrete evidence_refs check
    evidence = raw.get("evidence_refs")
    if not isinstance(evidence, list) or not all(isinstance(x, str) for x in evidence):
        findings.append(
            Finding(
                code="MISSING_EVIDENCE_REFS",
                severity="error",
                message="evidence_refs must be a non-empty list of strings",
                file=receipt_path,
            )
        )
    else:
        clean_ev = [x.strip() for x in evidence if x.strip()]
        if not clean_ev:
            findings.append(
                Finding(
                    code="MISSING_EVIDENCE_REFS",
                    severity="error",
                    message="evidence_refs must contain at least one non-empty evidence reference",
                    file=receipt_path,
                )
            )

    # 9. Optional distinct session IDs check
    author_sid = raw.get("author_session_id")
    reviewer_sid = raw.get("reviewer_session_id")
    if author_sid is not None and not isinstance(author_sid, str):
        findings.append(
            Finding(
                code="INVALID_SESSION_ID",
                severity="error",
                message="author_session_id must be a string",
                file=receipt_path,
            )
        )
    if reviewer_sid is not None and not isinstance(reviewer_sid, str):
        findings.append(
            Finding(
                code="INVALID_SESSION_ID",
                severity="error",
                message="reviewer_session_id must be a string",
                file=receipt_path,
            )
        )
    if (
        config.verify.require_distinct_sessions
        and isinstance(author_sid, str)
        and isinstance(reviewer_sid, str)
        and author_sid.strip()
        and reviewer_sid.strip()
        and author_sid.strip() == reviewer_sid.strip()
    ):
        findings.append(
            Finding(
                code="SAME_SESSION_ID",
                severity="error",
                message="reviewer_session_id must differ from author_session_id",
                file=receipt_path,
            )
        )

    # 10. Optional draft_files listed inside receipt
    combined_drafts: list[str] = list(draft_paths or [])
    receipt_drafts = raw.get("draft_files")
    if receipt_drafts is not None:
        if not isinstance(receipt_drafts, list) or not all(
            isinstance(x, str) for x in receipt_drafts
        ):
            findings.append(
                Finding(
                    code="INVALID_DRAFT_FILES",
                    severity="error",
                    message="draft_files in receipt must be a list of file paths",
                    file=receipt_path,
                )
            )
        else:
            for df in receipt_drafts:
                path_s = df.strip()
                if not path_s:
                    continue
                if not os.path.isfile(path_s):
                    findings.append(
                        Finding(
                            code="DRAFT_FILE_MISSING",
                            severity="error",
                            message=f"Draft file listed in receipt does not exist: {path_s}",
                            file=path_s,
                        )
                    )
                elif path_s not in combined_drafts:
                    combined_drafts.append(path_s)

    # 11. Run objective check layer unless explicitly skipped
    if not skip_check:
        chk = run_check(
            repo_root,
            config,
            base_ref=base_ref,
            draft_paths=combined_drafts,
            fake_timers=fake_timers,
            allow_dirty=allow_dirty,
        )
        result.check_result = chk
        findings.extend(chk.findings)

    return result
