"""Secret/local-path/AI-trailer scanning, diff budgets, and `run_check` orchestrator."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
import os
import re
from typing import Any

from no_slop_pr.checks.ai_policy import (
    FORBIDDEN_TRAILER_MESSAGE,
    evaluate as evaluate_ai_policy,
    mask_disclosure_section,
    scan_draft_ai_footer,
)
from no_slop_pr.checks.diff import classify_file, is_generated, is_ignored, parse_unified_diff, renamed_out_of_tests
from no_slop_pr.checks.hygiene import check_flaky_sleeps, check_weakened_tests
from no_slop_pr.checks.import_boundary import BoundaryRule, evaluate_import_boundaries
from no_slop_pr.config import (
    DEFAULT_CONFIG_FILENAME,
    AiPolicyConfig,
    BoundaryRuleConfig,
    Config,
    ConfigError,
    budget_blocks,
    build_boundary_rules,
    parse_minimal_yaml,
)
from no_slop_pr.git_ops import (
    GitError,
    detect_base_ref,
    get_commit_messages,
    get_deleted_paths,
    get_dirty_tracked_files,
    get_merge_base,
    get_numstat,
    get_unified_diff,
    read_file_at_ref,
    resolve_head_ref,
)
from no_slop_pr.models import BudgetReport, CheckResult, DiffMetrics, Finding, LineStat, err, notice, warn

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

# Redaction is deliberately wider than detection so quoted dissent never leaks shorter tokens or bare home dirs.
_REDACT_PEM_RE = re.compile(
    r"-----BEGIN [A-Z ]{0,20}PRIVATE KEY(?: BLOCK)?-----.*?"
    r"(?:-----END [A-Z ]{0,20}PRIVATE KEY(?: BLOCK)?-----|\Z)",
    re.DOTALL,
)
_REDACT_PEM_END_RE = re.compile(
    r"\A.*?-----END [A-Z ]{0,20}PRIVATE KEY(?: BLOCK)?-----",
    re.DOTALL,
)
_REDACT_BEARER_RE = re.compile(
    r"(Authorization\s*:\s*Bearer\s+)[A-Za-z0-9._~+/=-]+",
    re.IGNORECASE,
)
_REDACT_SHORT_SECRET_RE = re.compile(
    r"\bsk-(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{8,}"
    r"|\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}"
    r"|\b(?:gh[pousr]|github_pat)_[A-Za-z0-9_]{8,}",
    re.ASCII,
)
_REDACT_BARE_HOME_RE = re.compile(
    r"(?<![A-Za-z0-9_])/(?:(?:mnt/)?[A-Za-z]/Users|var/home|home|Users)/"
    r"(?!(?:node|runner|vscode|app)(?![A-Za-z0-9._-]))[A-Za-z0-9._-]+"
    r"|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+"
)


def redact_sensitive_text(text: str) -> str:
    """Redact local home paths and secret/token patterns in generated drafts or diagnostics."""
    out = _REDACT_PEM_RE.sub("[REDACTED_SECRET]", text)
    out = _REDACT_PEM_END_RE.sub("[REDACTED_SECRET]", out)
    out = _REDACT_BEARER_RE.sub(r"\1[REDACTED_SECRET]", out)
    for pat, _ in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED_SECRET]", out)
    out = _REDACT_SHORT_SECRET_RE.sub("[REDACTED_SECRET]", out)
    for pat, _ in _LOCAL_PATH_PATTERNS:
        out = pat.sub("[REDACTED_PATH]/", out)
    return _REDACT_BARE_HOME_RE.sub("[REDACTED_PATH]", out)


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
    for pat, raw_pat in extra:
        if pat.search(text):
            err(findings, "BLOCKED_PATTERN_MATCH", f"Matched custom blocked pattern ({raw_pat!r}) in {source}", source, line_no)


def _read_pr_body(
    pr_body_path: str | None, draft_paths: Sequence[str] | None
) -> str | None:
    """Return the text to search for a disclosure, or ``None`` if none was supplied."""
    if pr_body_path is not None:
        try:
            with open(pr_body_path, encoding="utf-8", errors="replace") as handle:
                return handle.read()
        except OSError as exc:
            raise ConfigError(f"cannot read PR body file {pr_body_path}: {exc}") from exc
    if not draft_paths:
        return None
    try:
        with open(draft_paths[0], encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return None


def _scan_draft_attribution(
    findings: list[Finding], paths: Iterable[str], policy: AiPolicyConfig
) -> None:
    """Flag AI trailers/footers in drafts, except inside the disclosure section."""
    if policy.trailer != "deny":
        return
    seen: set[str] = set()
    for path in paths:
        real = os.path.realpath(path)
        if real in seen:
            continue
        seen.add(real)
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        disclosure_lines = (
            mask_disclosure_section(text, policy.marker)
            if policy.location in ("either", "pr_body")
            else set()
        )
        for number, line in enumerate(text.splitlines(), start=1):
            if number not in disclosure_lines and scan_draft_ai_footer(line):
                err(
                    findings,
                    "FORBIDDEN_AI_TRAILER",
                    FORBIDDEN_TRAILER_MESSAGE,
                    path,
                    number,
                )


_BUDGET_EXEMPT_MAX_CHARS = 200
_CONTROL_CHAR_TABLE: dict[int, str | None] = {
    **{o: None for o in (*range(32), *range(127, 160))},
    **{ord(ch): " " for ch in "\r\n\t"},
}


def normalize_budget_exempt(reason: str | None) -> str | None:
    """Reduce an exemption reason to one printable line of at most 200 characters."""
    if reason is None:
        return None
    normalized = " ".join(reason.translate(_CONTROL_CHAR_TABLE).split())
    if not normalized:
        raise ConfigError("--budget-exempt reason must not be empty")
    return normalized[:_BUDGET_EXEMPT_MAX_CHARS].rstrip()


def _check_budgets(
    metrics: DiffMetrics,
    config: Config,
    findings: list[Finding],
    *,
    generated: LineStat | None = None,
    pure_renames: int = 0,
    has_pure_rename_prod: bool = False,
    exempt_reason: str | None = None,
) -> BudgetReport:
    b = config.budget
    if metrics.binary_files:
        err(findings, "BINARY_FILES_IN_DIFF", f"Unexpected binary file(s): {', '.join(metrics.binary_files[:5])}", metrics.binary_files[0])
    if not metrics.prod_files and not has_pure_rename_prod:
        if b.require_prod_files:
            err(findings, "ZERO_PROD_FILES", "Diff touches 0 production files")
        elif not (b.allow_doc_changes and metrics.doc_files and not metrics.test_files and not metrics.binary_files):
            warn(findings, "ZERO_PROD_FILES", "Diff touches 0 production files")

    exempt_applied = False
    advisory_default_triggered = False
    for key, code, label, actual, limit in (
        ("max_prod_net_lines", "PROD_NET_BUDGET_EXCEEDED", "Production net lines", metrics.prod_net, b.max_prod_net_lines),
        ("max_prod_added_lines", "PROD_ADDED_BUDGET_EXCEEDED", "Production added lines", metrics.prod_added, b.max_prod_added_lines),
        ("max_test_net_lines", "TEST_NET_BUDGET_EXCEEDED", "Test net lines", metrics.test_net, b.max_test_net_lines),
        ("max_test_added_lines", "TEST_ADDED_BUDGET_EXCEEDED", "Test added lines", metrics.test_added, b.max_test_added_lines),
    ):
        if limit is None or actual <= limit:
            continue
        exceeded = f"{label} (+{actual}) exceed budget (max {limit})"
        if not budget_blocks(b, key):
            warn(findings, code, f"{exceeded}; consider splitting into smaller slices")
            if "enforce" not in b.explicit_keys:
                advisory_default_triggered = True
        elif exempt_reason is not None:
            exempt_applied = True
            warn(findings, code, f"{exceeded}; exempted via --budget-exempt; consider splitting into smaller slices")
        else:
            err(findings, code, exceeded)

    if advisory_default_triggered:
        notice(
            findings,
            "BUDGET_ADVISORY_DEFAULT",
            "One or more default line budgets were exceeded (advisory only); "
            "set budget.enforce: block in .no-slop-pr.yml to block on exceeded line budgets",
        )
    if exempt_applied and exempt_reason is not None:
        notice(findings, "BUDGET_EXEMPTED", f"Blocking line budget(s) exempted: {exempt_reason}")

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

    return BudgetReport(
        prod=LineStat(len(metrics.prod_files), metrics.prod_added, metrics.prod_deleted, metrics.prod_net),
        test=LineStat(len(metrics.test_files), metrics.test_added, metrics.test_deleted, metrics.test_net),
        generated=generated if generated is not None else LineStat(),
        pure_renames=pure_renames,
        exempt_reason=exempt_reason,
        exempt_applied=exempt_applied,
    )


def _to_boundary_rules(configs: Iterable[BoundaryRuleConfig]) -> tuple[BoundaryRule, ...]:
    """Convert config-layer rules into the type the config-agnostic check accepts."""
    return tuple(
        BoundaryRule(
            rule_id=c.rule_id,
            from_globs=c.from_globs,
            deny=c.deny,
            reason=c.reason,
            exclude=c.exclude,
            level=c.level,
        )
        for c in configs
    )


def _tree_boundary_rules(repo_root: str, rev: str) -> tuple[tuple[BoundaryRule, ...] | None, bool]:
    """Read the rules committed at `rev` for comparison only, as `(rules, unparsable)`."""
    text = read_file_at_ref(repo_root, rev, DEFAULT_CONFIG_FILENAME)
    if text is None:
        return (), False
    try:
        return _to_boundary_rules(build_boundary_rules(parse_minimal_yaml(text).get("boundaries"))), False
    except ConfigError:
        return None, True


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
    ai_used: bool | None = None,
    pr_body_path: str | None = None,
    disclosure_blocking: bool = True,
    budget_exempt: str | None = None,
) -> CheckResult:
    """Run all objective `no-slop-pr check` rules against a git repository."""
    exempt_reason = normalize_budget_exempt(budget_exempt)
    pr_body_text = _read_pr_body(pr_body_path, draft_paths)
    resolved_base = detect_base_ref(repo_root, base_ref)
    head_sha, branch = resolve_head_ref(repo_root, head_ref)
    auditing_live_head = head_ref is None or head_ref.strip() == "HEAD"
    findings: list[Finding] = []
    metrics = DiffMetrics()

    if branch in ("main", "master"):
        branch_msg = f"Current branch is {branch!r}; use a dedicated feature branch for PR work."
        if config.verify.require_feature_branch:
            err(findings, "ON_DEFAULT_BRANCH", branch_msg)
        else:
            warn(findings, "ON_DEFAULT_BRANCH", branch_msg)

    if auditing_live_head and not allow_dirty:
        dirty = get_dirty_tracked_files(repo_root)
        if dirty:
            err(findings, "DIRTY_TRACKED_WORKTREE", f"Commit or clean {len(dirty)} dirty tracked file(s): {', '.join(dirty[:4])}", dirty[0])

    numstats = get_numstat(repo_root, resolved_base, head_sha)
    deleted_binaries = get_deleted_paths(repo_root, resolved_base, head_sha) if any(st.is_binary for st in numstats) else set()
    pure_renames = gen_files = gen_added = gen_deleted = 0
    has_pure_rename_prod = False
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
            pure_renames += 1
            if classify_file(st.path) == "prod":
                has_pure_rename_prod = True
            continue
        if st.is_binary:
            if st.path not in deleted_binaries:
                metrics.binary_files.append(st.path)
            continue
        kind, added, deleted = classify_file(st.path), st.added or 0, st.deleted or 0
        # Overlapping "of which" view: these lines still count toward prod/test below.
        if kind in ("prod", "test") and is_generated(st.path):
            gen_files += 1
            gen_added += added
            gen_deleted += deleted
        if kind == "prod":
            metrics.prod_files.append(st.path)
            metrics.prod_added, metrics.prod_deleted = metrics.prod_added + added, metrics.prod_deleted + deleted
        elif kind == "test":
            metrics.test_files.append(st.path)
            metrics.test_added, metrics.test_deleted = metrics.test_added + added, metrics.test_deleted + deleted
        elif kind == "doc":
            metrics.doc_files.append(st.path)
            metrics.doc_added, metrics.doc_deleted = metrics.doc_added + added, metrics.doc_deleted + deleted

    budget_report = _check_budgets(
        metrics,
        config,
        findings,
        generated=LineStat(gen_files, gen_added, gen_deleted, gen_added - gen_deleted),
        pure_renames=pure_renames,
        has_pure_rename_prod=has_pure_rename_prod,
        exempt_reason=exempt_reason,
    )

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

    _scan_draft_attribution(findings, draft_paths or [], config.ai_policy)

    ai_res = evaluate_ai_policy(
        repo_root,
        resolved_base,
        head_sha,
        config.ai_policy,
        ai_used=ai_used,
        pr_body=pr_body_text,
        disclosure_blocking=disclosure_blocking,
    )
    findings.extend(ai_res.findings)

    # Runs last so the order of all other findings is unaffected by `boundaries`.
    boundaries: dict[str, Any] | None = None
    if config.boundaries:
        # Enforced rules come from base tip, while file contents and base-tree rules match `base...head`.
        try:
            boundary_base = get_merge_base(repo_root, resolved_base, head_sha)
        except GitError:
            boundary_base = resolved_base
        base_tree_rules, _ = _tree_boundary_rules(repo_root, boundary_base)
        head_tree_rules, head_unparsable = _tree_boundary_rules(repo_root, head_sha)
        report = evaluate_import_boundaries(
            repo_root,
            boundary_base,
            head_sha,
            _to_boundary_rules(config.boundaries),
            numstats,
            base_rules=base_tree_rules,
            head_rules=head_tree_rules,
            head_config_unparsable=head_unparsable,
        )
        findings.extend(report.findings)
        boundaries = report.to_dict()

    return CheckResult(
        config.profile,
        branch,
        head_sha,
        findings,
        resolved_base,
        metrics,
        checked_drafts,
        budget=budget_report.to_dict(),
        ai_policy=ai_res.summary,
        boundaries=boundaries,
    )
