"""Unified human-readable output formatters for CLI commands (Layer 1)."""

from __future__ import annotations

from typing import Any

from no_slop_pr.agent_runner import TRUST_NOTE
from no_slop_pr.models import CheckResult, Finding, VerifyResult


def _format_finding(prefix: str, f: Finding) -> str:
    loc = f"{f.file}:{f.line}: " if f.file and f.line is not None else (f"{f.file}: " if f.file else "")
    return f"  {prefix} [{f.code}] {loc}{f.message}"


def format_result_human(command: str, res: CheckResult | VerifyResult) -> str:
    status = "PASS" if res.passed else f"FAIL ({len(res.errors)} error(s))"
    if isinstance(res, VerifyResult):
        header = f"no-slop-pr {command}: {status} (profile={res.profile}, head={res.head_sha[:10]}, receipt={res.receipt_path})"
        metrics = res.check_result.metrics if res.check_result else None
    else:
        header = f"no-slop-pr {command}: {status} (profile={res.profile}, base={res.base_ref}, head={res.head_sha[:10]})"
        metrics = res.metrics
    lines = [header]
    if metrics is not None:
        lines.append(
            f"diff: prod={len(metrics.prod_files)} file(s) (+{metrics.prod_added}/-{metrics.prod_deleted}, net {metrics.prod_net:+d}) | "
            f"test={len(metrics.test_files)} file(s) (+{metrics.test_added}/-{metrics.test_deleted}, net {metrics.test_net:+d}) | "
            f"doc={len(metrics.doc_files)} file(s)"
        )
    if res.errors:
        lines.extend(["ERRORS:", *(_format_finding("-", f) for f in res.errors)])
    if res.warnings:
        lines.extend(["WARNINGS:", *(_format_finding("!", f) for f in res.warnings)])
    return "\n".join(lines)


def format_review_human(
    review: dict[str, Any],
    adapter: str,
    receipt_path: str,
    notes: list[str],
    res: VerifyResult,
) -> str:
    lines = [
        f"no-slop-pr review: {review['verdict']} (adapter={adapter}, reviewer_model={review['reviewer_model']})",
        f"summary: {review['summary'] or '(none)'}",
        f"caller_reachability: {review['caller_reachability']}",
        f"niche_preconditions: {'; '.join(review['niche_preconditions']) or 'none'}",
        f"failure_mode_hits: {', '.join(review['failure_mode_hits']) or 'none'}",
        "findings:" if review["findings"] else "findings: none",
        *(f"  - {f['file']}: {f['reason']} -> {f['fix']}" for f in review["findings"]),
        f"receipt: {receipt_path}",
    ]
    return "\n".join([*lines, format_result_human("verify", res), *(f"note: {n}" for n in notes), f"note: {TRUST_NOTE}"])


def format_triage_human(
    triage: dict[str, Any],
    *,
    mode: str,
    adapter: str,
    findings: list[Finding],
) -> str:
    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings if f.severity == "warning"]
    status = "GO (BLOCKED BY POLICY)" if triage["verdict"] == "GO" and errors else triage["verdict"]
    lines = [
        f"no-slop-pr triage: {status} (mode={mode}, adapter={adapter}, reviewer_model={triage['reviewer_model']}, tier={triage['complexity_tier']})",
        f"summary: {triage['summary']}",
        f"caller_reachability: {triage['caller_reachability']}",
        f"niche_preconditions: {'; '.join(triage['niche_preconditions']) or 'none'}",
        f"risk_flags: {', '.join(triage['risk_flags']) or 'none'}",
        f"minimal_fix_plan: {triage['minimal_fix_plan'] or '(none)'}",
        "evidence_refs:" if triage["evidence_refs"] else "evidence_refs: none",
        *(f"  - {ref}" for ref in triage["evidence_refs"]),
    ]
    if errors:
        lines.extend(["ERRORS:", *(f"  - [{f.code}] {f.message}" for f in errors)])
    if warnings:
        lines.extend(["WARNINGS:", *(f"  ! [{f.code}] {f.message}" for f in warnings)])
    lines.append(f"note: {TRUST_NOTE}")
    return "\n".join(lines)
