"""Unified human-readable output formatters for CLI commands (Layer 1)."""

from __future__ import annotations

from typing import Any, Sequence

from no_slop_pr.models import TRUST_NOTE, CheckResult, Finding, RunState, VerifyResult
from no_slop_pr.pipeline.guards import build_controversy_banner, text_items
from no_slop_pr.pipeline.usage import render_usage_table_markdown


def _format_finding(prefix: str, f: Finding) -> str:
    loc = f"{f.file}:{f.line}: " if f.file and f.line is not None else (f"{f.file}: " if f.file else "")
    return f"  {prefix} [{f.code}] {loc}{f.message}"


def _format_budget(budget: dict[str, Any] | None) -> str | None:
    if budget is None:
        return None
    segments: list[str] = []
    gen = budget["generated"]
    if gen["files"] > 0:
        segments.append(f"generated={gen['files']} file(s) (+{gen['added']}/-{gen['deleted']}, net {gen['net']:+d}, of which prod/test)")
    if budget["pure_renames"] > 0:
        segments.append(f"pure_renames={budget['pure_renames']}")
    if budget["exempt_reason"]:
        state = "applied" if budget["exempt_applied"] else "not needed"
        segments.append(f"exempt: {budget['exempt_reason']} ({state})")
    return f"budget: {' | '.join(segments)}" if segments else None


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
    budget_line = _format_budget(res.budget)
    if budget_line is not None:
        lines.append(budget_line)
    if res.repro_verify is not None and not any(f.code.startswith("REPRO_") for f in res.findings):
        lines.append(f"CHK-REPRO-REVERSE: {res.repro_verify['status']} ({res.repro_verify['reason']})")
    if res.boundaries is not None:
        b = res.boundaries
        lines.append(
            f"boundaries: rules={len(b['rules_evaluated'])}, files={b['files_scanned']}, "
            f"violations={len(b['violations'])}, relaxations={len(b['relaxations'])}"
        )
    if res.errors:
        lines.extend(["ERRORS:", *(_format_finding("-", f) for f in res.errors)])
    if res.warnings:
        lines.extend(["WARNINGS:", *(_format_finding("!", f) for f in res.warnings)])
    if res.notices:
        lines.extend(["NOTICES:", *(_format_finding("i", f) for f in res.notices)])
    return "\n".join(lines)


def _one_line(value: Any) -> str:
    """Collapse whitespace so model-written text cannot forge extra output lines."""
    return " ".join(str(value or "").split())


def _format_semantic_review(semantic_review: dict[str, Any]) -> list[str]:
    """Render the advisory semantic review; unverified claims are counted, never shown."""
    lines = ["Semantic review (advisory, does not affect the verdict):"]
    for item in semantic_review.get("verified") or []:
        lines.append(f"- [{item['rule_id']}] {_one_line(item.get('claim'))}")
        for side in ("head", "base"):
            citations = [
                f"{_one_line(ev.get('path'))}:{ev.get('line')}" for ev in item.get(f"{side}_evidence") or []
            ]
            if citations:
                lines.append(f"  {side}: {', '.join(citations)}")
        question = _one_line(item.get("question_to_author"))
        if question:
            lines.append(f"  question: {question}")

    unverified = semantic_review.get("unverified") or []
    if unverified:
        lines.append(f"unverified: {len(unverified)} item(s) omitted (ungrounded citations)")

    for item in semantic_review.get("insufficient_context") or []:
        text = _one_line(item.get("question_to_author")) or _one_line(item.get("bucket_reason")) or "insufficient context"
        lines.append(f"insufficient_context [{item['rule_id']}]: {text}")

    clear = dict.fromkeys(str(item["rule_id"]) for item in semantic_review.get("clear") or [])
    parse_errors = semantic_review.get("parse_errors") or []
    lines.append(f"clear: {', '.join(clear) or 'none'} | parse_errors: {len(parse_errors)}")
    return lines


def _review_banner_entry(review: dict[str, Any]) -> dict[str, Any]:
    """Map one review payload onto a build_controversy_banner() entry."""
    keys = (
        "caller_reachability",
        "score_total",
        "effective_max",
        "summary",
        "verdict",
        "failure_mode_hits",
        "vetoes",
        "dissent_verbatim",
    )
    reasons = [f.get("reason") for f in review["findings"] if f.get("severity") != "nit"]
    return {
        **{key: review.get(key) for key in keys},
        "blocking_issues": [*text_items(review.get("blocking_issues")), *text_items(reasons)],
    }


def format_review_human(
    review: dict[str, Any],
    adapter: str,
    receipt_path: str,
    notes: list[str],
    res: VerifyResult,
    semantic_review: dict[str, Any] | None = None,
    *,
    attempts: Sequence[dict[str, Any]] | None = None,
) -> str:
    lines = [
        f"no-slop-pr review: {review['verdict']} (adapter={adapter}, reviewer_model={review['reviewer_model']})",
        f"summary: {review['summary'] or '(none)'}",
        f"caller_reachability: {review['caller_reachability']}",
        f"niche_preconditions: {'; '.join(review['niche_preconditions']) or 'none'}",
        f"failure_mode_hits: {', '.join(review['failure_mode_hits']) or 'none'}",
        "findings:" if review["findings"] else "findings: none",
        *(
            f"  - {'[nit] ' if f.get('severity') == 'nit' else ''}{f['file']}: {f['reason']} -> {f['fix']}"
            for f in review["findings"]
        ),
        f"receipt: {receipt_path}",
    ]
    semantic_lines = _format_semantic_review(semantic_review) if semantic_review is not None else []
    body = "\n".join(
        [
            *lines,
            format_result_human("verify", res),
            *(f"note: {n}" for n in notes),
            f"note: {TRUST_NOTE}",
            *semantic_lines,
        ]
    )
    banner = build_controversy_banner(attempts if attempts is not None else [_review_banner_entry(review)])
    return f"{banner}\n\n{body}" if banner else body


def format_triage_human(
    triage: dict[str, Any],
    *,
    mode: str,
    adapter: str,
    findings: list[Finding],
) -> str:
    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings if f.severity == "warning"]
    notices = [f for f in findings if f.severity == "notice"]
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
    if notices:
        lines.extend(["NOTICES:", *(f"  i [{f.code}] {f.message}" for f in notices)])
    lines.append(f"note: {TRUST_NOTE}")
    return "\n".join(lines)


def format_run_plan_human(plan: dict[str, Any]) -> str:
    """Render a `no-slop-pr run --dry-run` blueprint plan for humans."""
    max_cost = plan.get("max_cost_usd")
    max_cost_str = f"${max_cost:.4f}" if max_cost is not None else "unlimited"
    max_tok = plan.get("max_tokens")
    max_tok_str = str(max_tok) if max_tok is not None else "unlimited"
    agent_parts = [
        f"coder={plan['coder_agent']}:{plan['coder_model'] or '(default)'}",
    ]
    if plan.get("coder_retry_agent") or plan.get("coder_retry_model"):
        agent_parts.append(
            f"coder_retry={plan.get('coder_retry_agent') or plan['coder_agent']}:{plan.get('coder_retry_model') or '(default)'}"
        )
    agent_parts.append(f"reviewer={plan['reviewer_agent']}:{plan['reviewer_model'] or '(default)'}")
    if plan.get("angle_b_agent") or plan.get("angle_b_model"):
        agent_parts.append(
            f"angle_b={plan.get('angle_b_agent') or plan['reviewer_agent']}:{plan.get('angle_b_model') or '(default)'}"
        )
    agent_parts.append(f"triage={plan['triage_agent']}:{plan['triage_model'] or '(default)'}")
    lines = [
        f"no-slop-pr run: DRY-RUN (run_id={plan['run_id']}, resume_from={plan['phase']})",
        f"task: {plan['title']} (source={plan['source']}, trust={plan['trust']})",
        f"repo: {plan['repo_root']} (base={plan['base_ref']} @ {plan['base_sha'][:12]})",
        f"isolation: branch={plan['branch_name']} | worktree={plan['worktree_dir']}",
        f"state_dir: {plan['state_dir']}",
        "agents: " + " | ".join(agent_parts),
        (
            f"limits: max_rounds={plan['max_rounds']}, timeout={plan['timeout']}s, cmd_timeout={plan['cmd_timeout']}s, "
            f"profile={plan['profile']}, mode={plan['mode']}, review_lane={plan.get('review_lane', 'auto')}, "
            f"issue_policy={plan.get('issue_policy', 'require-endorsement')}"
        ),
        f"token_controls: hydrate_max_bytes={plan.get('hydrate_max_bytes', 25000)}, max_tokens={max_tok_str}, max_cost_usd={max_cost_str}",
        "phases:",
        *(f"  - {step}" for step in plan["phases"]),
    ]
    if plan.get("sanitization_notes"):
        lines.append(f"sanitization: {'; '.join(plan['sanitization_notes'])}")
    lines.append("note: dry-run only; no worktree created and no agents executed.")
    return "\n".join(lines)


def format_run_result_human(state: RunState, *, state_dir: str) -> str:
    """Render the final outcome of a `no-slop-pr run` execution."""
    lines = [
        f"no-slop-pr run: {state.phase.upper()} (run_id={state.run_id})",
        f"task: {state.brief.title} (source={state.brief.source}, trust={state.brief.trust})",
        f"repo: {state.repo_root} (base={state.base_ref} @ {state.base_sha[:12]})",
    ]
    if state.branch_name and state.worktree_path:
        lines.append(f"worktree: {state.worktree_path} (branch={state.branch_name})")
    lines.append(f"state_dir: {state_dir}")
    if state.repro_command:
        lines.append(f"repro: {state.repro_command} (red_exit={state.repro_red_exit_code})")
    if state.attempts:
        lines.append("attempts:")
        for att in state.attempts:
            reasons = f" | blocked: {'; '.join(att.blocking_reasons[:3])}" if att.blocking_reasons else ""
            lane_part = f" lane={att.review_lane_used}" if att.review_lane_used else ""
            ab_part = (
                f" angle_b={att.review_angle_b_verdict}({att.review_angle_b_score}/100)"
                if att.review_angle_b_verdict
                else ""
            )
            lines.append(
                f"  - round {att.round_num}: repro={att.repro_exit_code} test={att.test_exit_code} "
                f"check={att.check_verdict or '-'} review={att.review_verdict or '-'}{ab_part}{lane_part}{reasons}"
            )
    if state.review_receipt_path:
        lines.append(f"review_receipt: {state.review_receipt_path}")
    if state.review_angle_b_receipt_path:
        lines.append(f"review_angle_b_receipt: {state.review_angle_b_receipt_path}")
    if state.pr_draft_path:
        lines.append(f"pr_draft: {state.pr_draft_path}")
    if state.stop_reason:
        lines.append(f"stop_reason: {state.stop_reason}")
    if isinstance(state.hydration_stats, dict):
        h = state.hydration_stats
        lines.append(
            f"hydration: files={len(h.get('files_included') or [])}, "
            f"symbols={len(h.get('symbols_matched') or [])}, "
            f"related_tests={len(h.get('related_tests') or [])}, "
            f"bytes={h.get('bytes_total', 0)}, truncated={bool(h.get('truncated', False))}"
        )
    if state.usage_ledger:
        lines.append("usage:")
        lines.append(render_usage_table_markdown(state.usage_ledger))
    if state.phase == "completed" and state.branch_name and state.worktree_path:
        lines.append(
            f"next: Not pushed. Inspect branch {state.branch_name} in {state.worktree_path} and PR draft before pushing."
        )
    return "\n".join(lines)
