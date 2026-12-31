"""Secret/local-path/AI-trailer scanning, diff budgets, and `run_check` orchestrator."""

from __future__ import annotations

import re

from no_slop_pr.checks.diff import classify_file, is_ignored, parse_unified_diff, renamed_out_of_tests
from no_slop_pr.checks.hygiene import check_flaky_sleeps, check_weakened_tests
from no_slop_pr.config import DEFAULT_CONFIG_FILENAME, Config, ConfigError
from no_slop_pr.git_ops import (
    detect_base_ref,
    get_commit_messages,
    get_deleted_paths,
    get_dirty_tracked_files,
    get_numstat,
    get_unified_diff,
    resolve_head_ref,
)
from no_slop_pr.models import CheckResult, DiffMetrics, Finding, err, warn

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
_AI_TOOLS_CORE = (
    r"claude|anthropic|codex|openai|gemini|copilot|cursor|windsurf|antigravity|"
    r"chatgpt|\bgpt(?:-[a-z0-9.]+|\d+)?\b|\bdevin\b|\baider\b|\bcline\b|"
    r"\broo[\s_-]?code\b|\bopenhands\b|\bswe[\s_-]?agent\b|\bqwen\b|\bdeepseek\b"
)
_FOOTER_PREFIX = r"^\s*(?:(?:<!--|[-+*>_~`\[\(🤖])\s*)*"
_AI_TRAILER_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"^\s*(?:[-*+>]\s+)?Co-Authored-" r"By:\s*.*(?:"
            + _AI_TOOLS_CORE
            + r"|noreply@anthropic\.com)",
            re.IGNORECASE,
        ),
        "AI Co-Authored trailer",
    ),
    (
        re.compile(
            _FOOTER_PREFIX
            + r"(?:This\s+(?:PR|pull\s+request|commit|patch)\s+was\s+)?"
            + r"(?:Generated|Created|Written|Authored)\s+(?:with|by)\s+[*_~`\[\(]*(?:"
            + _AI_TOOLS_CORE
            + r"|\bAI\b)",
            re.IGNORECASE,
        ),
        "AI attribution footer",
    ),
    (
        re.compile(
            r"^\s*(?:(?:<!--|[-+*>_~`\[\(])\s*)*🤖\s*.*(?:"
            + _AI_TOOLS_CORE
            + r"|\bAI\b)",
            re.IGNORECASE,
        ),
        "AI attribution footer",
    ),
)


def _scan_text(
    text: str,
    source: str,
    line_no: int | None,
    config: Config,
    extra: list[tuple[re.Pattern[str], str]],
    findings: list[Finding],
) -> None:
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

    numstats = get_numstat(repo_root, resolved_base, head_sha)
    deleted_binaries = get_deleted_paths(repo_root, resolved_base, head_sha) if any(st.is_binary for st in numstats) else set()
    for st in numstats:
        if st.path == DEFAULT_CONFIG_FILENAME or st.old_path == DEFAULT_CONFIG_FILENAME:
            (warn if explicit_config else err)(
                findings,
                "CONFIG_CHANGED_IN_DIFF",
                f"Diff modifies {DEFAULT_CONFIG_FILENAME}; gate rules load from {resolved_base} (pass --config explicitly for intentional config PRs)",
                DEFAULT_CONFIG_FILENAME,
            )
        if is_ignored(st.path, config.checks.ignore_paths):
            continue
        if st.old_path is not None and config.checks.block_weakened_tests and renamed_out_of_tests(st.old_path, st.path):
            err(findings, "WEAKENED_EXISTING_TEST", f"Test file renamed out of test discovery: {st.old_path} -> {st.path}", st.path)
        if st.is_pure_rename:
            continue
        if st.is_binary:
            if st.path not in deleted_binaries:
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
        if is_ignored(fd.path, config.checks.ignore_paths):
            continue
        if classify_file(fd.path) == "test":
            if config.checks.block_weakened_tests:
                check_weakened_tests(fd, findings)
            if config.checks.block_flaky_sleep_in_tests:
                check_flaky_sleeps(repo_root, fd, fake_timers, findings, head_ref=head_sha)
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
