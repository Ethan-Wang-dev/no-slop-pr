"""CLI handler for `no-slop-pr run` Blueprint Bug-to-PR pipeline (Layer 2)."""

from __future__ import annotations

import argparse
from dataclasses import replace
import hashlib
import json
import math
import os
import shlex
import sys
from typing import Any

from no_slop_pr.agent_runner import (
    ADAPTERS,
    AGENT_CHOICES,
    TRUST_NOTE,
    resolve_agent,
    resolve_coding_agent,
    run_readonly_agent_captured,
)
from no_slop_pr.checks.ai_policy import CONTRIBUTION_FORBIDDEN_MESSAGE
from no_slop_pr.commands.review import (
    ReviewError,
    build_angle_b_prompt,
    build_angle_b_receipt,
    build_prompt as build_review_prompt,
    build_receipt,
    parse_agent_output as parse_review_output,
    parse_angle_b_output,
    validate_issue_author,
    write_receipt,
)
from no_slop_pr.commands.triage import (
    build_triage_prompt,
    evaluate_triage_policy,
    parse_triage_output,
)
from no_slop_pr.config import Config, ConfigError, MAX_RUN_ROUNDS, MIN_RUN_ROUNDS, VALID_REVIEW_LANES, load_config
from no_slop_pr.formatting import format_run_plan_human, format_run_result_human
from no_slop_pr.git_ops import (
    GitError,
    branch_exists,
    detect_base_ref,
    get_repo_root,
    get_symbolic_head,
    resolve_commit_sha,
    resolve_head_ref,
    validate_branch_name,
)
from no_slop_pr.intake import fetch_github_issue, load_brief_file
from no_slop_pr.models import AgentError, IntakeError, PipelineError, RunState, TaskBrief
from no_slop_pr.pipeline import (
    STATE_FILENAME,
    AngleBStageResult,
    ReviewStageResult,
    RunOptions,
    StageRunners,
    TriageStageResult,
    UsageLedger,
    atomic_write_text,
    check_heterogeneity,
    default_branch_name,
    default_state_dir,
    effective_resume_phase,
    format_brief_for_prompt,
    generate_run_id,
    is_issue_endorsed,
    load_state,
    parse_usage_from_output,
    run_pipeline,
    sanitize_json_value,
    validate_off_repo_dir,
    validate_resumable_state,
    verify_angle_b_receipt,
)
from no_slop_pr.prompts import (
    ANGLE_B_GEMINI_INSTRUCTION,
    GEMINI_INSTRUCTION,
    HARNESS_VERIFICATION_NOTE,
    TRIAGE_GEMINI_INSTRUCTION,
)
from no_slop_pr.verify import extract_model_family, is_placeholder_model, verify_receipt


def _validate_agent_cmd_pair(role: str, agent: str, cmd: str | None) -> None:
    if agent == "custom":
        try:
            argv = shlex.split(cmd or "")
        except ValueError as exc:
            raise PipelineError(f"Invalid --{role}-cmd quoting: {exc}") from exc
        if not argv:
            raise PipelineError(f"--{role}-agent custom requires a non-empty --{role}-cmd")
    elif cmd:
        raise PipelineError(f"--{role}-cmd is only valid with --{role}-agent custom")


def _planned_phases(
    start_phase: str,
    *,
    skip_triage: bool,
    skip_repro: bool,
    has_repro_cmd: bool,
    has_test_cmd: bool,
    max_rounds: int,
    has_setup_cmd: bool = False,
) -> list[str]:
    phases: list[str] = []
    order = {"init": 0, "triaged": 1, "isolated": 2, "reproduced": 3, "fixing": 4, "verified": 5}
    rank = order.get(start_phase, 0)
    if rank <= 0:
        phases.append(
            "1. triage (skipped via --skip-triage)"
            if skip_triage
            else "1. triage (independent read-only kill-switch)"
        )
    if rank <= 1:
        phases.append(
            "2. isolate (create off-repo git worktree on feature branch + run setup-cmd)"
            if has_setup_cmd
            else "2. isolate (create off-repo git worktree on feature branch)"
        )
    if rank <= 2:
        if skip_repro:
            phases.append("3. repro-first (skipped via --skip-repro)")
        elif has_repro_cmd:
            phases.append("3. repro-first (run explicit --repro-cmd and verify Red)")
        else:
            phases.append("3. repro-first (fresh Repro session + deterministic Red verification)")
    if rank <= 4:
        test_note = " -> test-cmd" if has_test_cmd else ""
        phases.append(
            f"4. bounded fix loop (max {max_rounds} round(s): fresh Fix -> guards -> repro Green{test_note} -> check -> cross-model review)"
        )
    phases.append("5. synthesize pr-draft.md (stop locally before git push)")
    return phases


def build_dry_run_plan(state: RunState, options: RunOptions, cfg: Config) -> dict[str, Any]:
    effective_repro = options.repro_cmd or state.repro_command or state.brief.repro_cmd
    effective_test = options.test_cmd or state.brief.test_cmd
    effective_issue_policy = options.issue_policy or cfg.run.issue_policy
    return {
        "dry_run": True,
        "run_id": state.run_id,
        "phase": state.phase,
        "source": state.brief.source,
        "trust": state.brief.trust,
        "title": state.brief.title,
        "issue_url": state.brief.issue_url,
        "issue_author": state.brief.issue_author,
        "author_association": state.brief.raw_metadata.get("author_association"),
        "maintainer_endorsed": state.brief.raw_metadata.get("maintainer_endorsed") is True,
        "issue_policy": effective_issue_policy,
        "confirmed_issue": options.confirmed_issue,
        "issue_endorsed": is_issue_endorsed(
            state.brief,
            issue_policy=effective_issue_policy,
            confirmed_issue=options.confirmed_issue,
        ),
        "protected_paths": list(cfg.run.protected_paths),
        "repo_root": state.repo_root,
        "base_ref": state.base_ref,
        "base_sha": state.base_sha,
        "state_dir": options.state_dir,
        "worktree_dir": options.worktree_dir,
        "branch_name": options.branch_name,
        "profile": cfg.profile,
        "mode": options.mode,
        "coder_agent": options.coder_agent,
        "coder_model": options.coder_model,
        "coder_retry_agent": options.coder_retry_agent,
        "coder_retry_model": options.coder_retry_model,
        "reviewer_agent": options.reviewer_agent,
        "reviewer_model": options.reviewer_model,
        "review_lane": options.review_lane,
        "angle_b_agent": options.angle_b_agent,
        "angle_b_model": options.angle_b_model,
        "triage_agent": options.triage_agent,
        "triage_model": options.triage_model,
        "repro_cmd": effective_repro,
        "test_cmd": effective_test,
        "setup_cmd": options.setup_cmd or None,
        "hydrate_max_bytes": options.hydrate_max_bytes,
        "max_tokens": options.max_tokens,
        "max_cost_usd": options.max_cost_usd,
        "max_rounds": options.max_rounds,
        "timeout": options.timeout,
        "cmd_timeout": options.cmd_timeout,
        "skip_triage": options.skip_triage,
        "skip_repro": options.skip_repro,
        "sanitization_notes": list(state.brief.raw_metadata.get("sanitization_notes", [])),
        "phases": _planned_phases(
            effective_resume_phase(state),
            skip_triage=options.skip_triage,
            skip_repro=options.skip_repro,
            has_repro_cmd=bool(effective_repro),
            has_test_cmd=bool(effective_test),
            max_rounds=options.max_rounds,
            has_setup_cmd=bool(options.setup_cmd),
        ),
    }


def _run_triage_stage(
    repo_root: str,
    brief: TaskBrief,
    cfg: Config,
    options: RunOptions,
    state_dir: str,
) -> TriageStageResult:
    effective_policy = options.issue_policy or cfg.run.issue_policy
    endorsed = is_issue_endorsed(
        brief,
        issue_policy=effective_policy,
        confirmed_issue=options.confirmed_issue,
    )
    endorsed_issue_url = brief.issue_url if endorsed else None
    idea = format_brief_for_prompt(
        brief,
        include_contracts=False,
        issue_policy=effective_policy,
        confirmed_issue=options.confirmed_issue,
    )
    prompt = build_triage_prompt(
        repo_root,
        idea,
        mode=options.mode,
        issue_url=endorsed_issue_url,
        hydrated_context=options.hydrated_context or None,
    )
    adapter, argv = resolve_agent(
        options.triage_agent,
        options.triage_cmd,
        options.triage_model,
        options.coder_model,
        instruction=TRIAGE_GEMINI_INSTRUCTION,
    )
    try:
        exec_res = run_readonly_agent_captured(adapter, argv, prompt, repo_root, options.timeout, operation="triage")
    except AgentError as exc:
        if exc.usage is None:
            exc.usage = parse_usage_from_output(
                exc.stdout,
                exc.stderr,
                prompt_chars=len(prompt),
                stage="triage",
                round_num=0,
                model=options.triage_model or adapter,
                duration_s=exc.duration_s,
            )
        raise
    stage_usage = parse_usage_from_output(
        exec_res.stdout,
        exec_res.stderr,
        prompt_chars=len(prompt),
        stage="triage",
        round_num=0,
        model=options.triage_model or adapter,
        duration_s=exec_res.duration_s,
    )
    try:
        triage = parse_triage_output(exec_res.stdout)
    except AgentError as exc:
        if exc.usage is None:
            exc.usage = stage_usage
        raise
    triage_model_label = triage.get("reviewer_model") or options.triage_model or adapter
    if triage_model_label != stage_usage.model:
        stage_usage = replace(stage_usage, model=triage_model_label)
    passed, findings = evaluate_triage_policy(triage, cfg, issue_url=endorsed_issue_url)
    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings if f.severity == "warning"]
    payload = {
        "triage": {**triage, "adapter": adapter, "mode": options.mode},
        "passed": passed,
        "policy_blocked": triage["verdict"] == "GO" and bool(errors),
        "findings": [f.to_dict() for f in findings],
        "errors": [f.to_dict() for f in errors],
        "warnings": [f.to_dict() for f in warnings],
        "issue_url": brief.issue_url,
        "issue_policy": effective_policy,
        "issue_endorsed": endorsed,
        "trust_note": TRUST_NOTE,
    }
    receipt_path = atomic_write_text(
        os.path.join(state_dir, "triage.json"),
        json.dumps(sanitize_json_value(payload), indent=2) + "\n",
    )
    summary = triage["summary"]
    if triage["verdict"] == "GO" and errors:
        summary = f"{summary} (blocked: {', '.join(f.code for f in errors)})"
    return TriageStageResult(
        passed=passed,
        verdict=triage["verdict"],
        receipt_path=receipt_path,
        summary=summary,
        payload=payload,
        usage=stage_usage,
    )


def _run_review_stage(
    worktree_path: str,
    base_sha: str,
    head_ref: str,
    brief: TaskBrief,
    cfg: Config,
    options: RunOptions,
    state_dir: str,
    round_num: int,
) -> ReviewStageResult:
    head_sha, head_label = resolve_head_ref(worktree_path, head_ref)
    effective_policy = options.issue_policy or cfg.run.issue_policy
    endorsed = is_issue_endorsed(
        brief,
        issue_policy=effective_policy,
        confirmed_issue=options.confirmed_issue,
    )
    endorsed_issue_url = brief.issue_url if endorsed else None
    pr_body = format_brief_for_prompt(
        brief,
        include_contracts=False,
        issue_policy=effective_policy,
        confirmed_issue=options.confirmed_issue,
    )
    if options.repro_files and not options.allow_repro_edit:
        locked_lines = "\n".join(f"- {p}" for p in sorted(options.repro_files))
        pr_body = (
            f"=== TRUSTED HARNESS CONSTRAINTS ===\n"
            f"The following reproduction test file(s) are SHA-256 locked by the harness and CANNOT be modified "
            f"during Fix rounds unless --allow-repro-edit is set:\n{locked_lines}\n"
            f"Do NOT ask the author to edit a SHA-256 locked file; if additional tests are genuinely needed, "
            f"request a separate test file or accept the locked reproduction test as-is.\n"
            f"=== END TRUSTED HARNESS CONSTRAINTS ===\n\n{pr_body}"
        )
    prompt = build_review_prompt(
        worktree_path,
        base_sha,
        head_label,
        head_sha,
        pr_body=pr_body,
        issue_url=endorsed_issue_url,
        handoff_json=options.handoff_json or None,
    )
    adapter, argv = resolve_agent(
        options.reviewer_agent,
        options.reviewer_cmd,
        options.reviewer_model,
        options.coder_model,
        instruction=GEMINI_INSTRUCTION,
    )
    try:
        exec_res = run_readonly_agent_captured(adapter, argv, prompt, worktree_path, options.timeout, operation="review")
    except AgentError as exc:
        if exc.usage is None:
            exc.usage = parse_usage_from_output(
                exc.stdout,
                exc.stderr,
                prompt_chars=len(prompt),
                stage="review",
                round_num=round_num,
                model=options.reviewer_model or adapter,
                duration_s=exc.duration_s,
            )
        raise
    stage_usage = parse_usage_from_output(
        exec_res.stdout,
        exec_res.stderr,
        prompt_chars=len(prompt),
        stage="review",
        round_num=round_num,
        model=options.reviewer_model or adapter,
        duration_s=exec_res.duration_s,
    )
    try:
        review = parse_review_output(exec_res.stdout)
    except AgentError as exc:
        if exc.usage is None:
            exc.usage = stage_usage
        raise
    rev_model_label = review.get("reviewer_model") or options.reviewer_model or adapter
    if rev_model_label != stage_usage.model:
        stage_usage = replace(stage_usage, model=rev_model_label)

    safe_author: str | None = None
    if endorsed_issue_url and brief.issue_author:
        try:
            safe_author = validate_issue_author(brief.issue_author)
        except ReviewError:
            safe_author = None

    receipt_out = os.path.join(state_dir, f"review-round-{round_num}.json")
    receipt = build_receipt(
        review,
        head_sha=head_sha,
        adapter=adapter,
        author_model=options.coder_model,
        issue_url=endorsed_issue_url,
        issue_author=safe_author,
    )
    receipt_path = write_receipt(receipt, receipt_out)

    verify_cfg = (
        replace(cfg, verify=replace(cfg.verify, require_distinct_reviewer_model=False))
        if options.allow_same_model
        else cfg
    )
    res = verify_receipt(
        worktree_path,
        receipt_path,
        verify_cfg,
        base_ref=base_sha,
        head_ref=head_ref,
        skip_check=True,
        explicit_config=bool(options.config_path),
        issue_endorsed=endorsed,
    )
    passed = review["verdict"] == "SHIP" and res.passed
    verify_errors = [f"[{f.code}] {f.message}" for f in res.errors]
    payload = {
        "review": {**review, "adapter": adapter},
        "receipt_path": receipt_path,
        "verify": res.to_dict(),
        "passed": passed,
        "trust_note": TRUST_NOTE,
    }
    return ReviewStageResult(
        passed=passed,
        verdict=review["verdict"],
        receipt_path=receipt_path,
        summary=review["summary"],
        reviewer_model=review["reviewer_model"],
        caller_reachability=review["caller_reachability"],
        findings=list(review["findings"]),
        verify_errors=verify_errors,
        payload=payload,
        usage=stage_usage,
    )


def _run_angle_b_stage(
    worktree_path: str,
    base_sha: str,
    head_ref: str,
    brief: TaskBrief,
    cfg: Config,
    options: RunOptions,
    state_dir: str,
    round_num: int,
    effective_tier: str,
    lane_reason: str,
) -> AngleBStageResult:
    head_sha, head_label = resolve_head_ref(worktree_path, head_ref)
    effective_policy = options.issue_policy or cfg.run.issue_policy
    endorsed = is_issue_endorsed(
        brief,
        issue_policy=effective_policy,
        confirmed_issue=options.confirmed_issue,
    )
    endorsed_issue_url = brief.issue_url if endorsed else None
    pr_body = format_brief_for_prompt(
        brief,
        include_contracts=False,
        issue_policy=effective_policy,
        confirmed_issue=options.confirmed_issue,
    )
    if options.repro_files and not options.allow_repro_edit:
        locked_lines = "\n".join(f"- {p}" for p in sorted(options.repro_files))
        pr_body = (
            f"=== TRUSTED HARNESS CONSTRAINTS ===\n"
            f"The following reproduction test file(s) are SHA-256 locked by the harness and CANNOT be modified "
            f"during Fix rounds unless --allow-repro-edit is set:\n{locked_lines}\n"
            f"Do NOT ask the author to edit a SHA-256 locked file; if additional tests are genuinely needed, "
            f"request a separate test file or accept the locked reproduction test as-is.\n"
            f"=== END TRUSTED HARNESS CONSTRAINTS ===\n\n{pr_body}"
        )
    pr_body = f"{HARNESS_VERIFICATION_NOTE}\n\n{pr_body}"
    prompt = build_angle_b_prompt(
        worktree_path,
        base_sha,
        head_label,
        head_sha,
        pr_body=pr_body,
        issue_url=endorsed_issue_url,
        handoff_json=options.handoff_json or None,
        effective_tier=effective_tier,
        lane_reason=lane_reason,
    )
    ab_agent = options.angle_b_agent or options.reviewer_agent
    if options.angle_b_cmd is not None:
        ab_cmd = options.angle_b_cmd
    elif ab_agent == "custom" and options.reviewer_agent == "custom":
        ab_cmd = options.reviewer_cmd
    elif options.angle_b_agent is not None:
        ab_cmd = None
    else:
        ab_cmd = options.reviewer_cmd
    ab_model = options.angle_b_model if options.angle_b_model is not None else options.reviewer_model
    adapter, argv = resolve_agent(
        ab_agent,
        ab_cmd,
        ab_model,
        options.coder_model,
        instruction=ANGLE_B_GEMINI_INSTRUCTION,
    )
    try:
        exec_res = run_readonly_agent_captured(
            adapter,
            argv,
            prompt,
            worktree_path,
            options.timeout,
            operation="angle-b-review",
        )
    except AgentError as exc:
        if exc.usage is None:
            exc.usage = parse_usage_from_output(
                exc.stdout,
                exc.stderr,
                prompt_chars=len(prompt),
                stage="review_angle_b",
                round_num=round_num,
                model=ab_model or adapter,
                duration_s=exc.duration_s,
            )
        raise
    stage_usage = parse_usage_from_output(
        exec_res.stdout,
        exec_res.stderr,
        prompt_chars=len(prompt),
        stage="review_angle_b",
        round_num=round_num,
        model=ab_model or adapter,
        duration_s=exec_res.duration_s,
    )
    try:
        angle_b = parse_angle_b_output(exec_res.stdout)
    except AgentError as exc:
        if exc.usage is None:
            exc.usage = stage_usage
        raise
    ab_model_label = angle_b.get("reviewer_model") or ab_model or adapter
    if ab_model_label != stage_usage.model:
        stage_usage = replace(stage_usage, model=ab_model_label)
    receipt = build_angle_b_receipt(
        angle_b,
        head_sha=head_sha,
        base_ref=base_sha,
        adapter=adapter,
        author_model=options.coder_model,
        reviewer_model=ab_model,
        effective_tier=effective_tier,
        lane_reason=lane_reason,
    )
    receipt_path = atomic_write_text(
        os.path.join(state_dir, f"review-angle-b-round-{round_num}.json"),
        json.dumps(sanitize_json_value(receipt), indent=2) + "\n",
    )
    vres = verify_angle_b_receipt(
        receipt_path,
        live_head=head_sha,
        author_model=options.coder_model,
        effective_tier=effective_tier,
        allow_same_model=options.allow_same_model,
        expected_base_refs=(base_sha,),
    )
    payload = {
        "angle_b": receipt,
        "receipt_path": receipt_path,
        "passed": vres.passed,
        "dropped": vres.dropped,
        "min_score": vres.min_score,
        "verify_errors": list(vres.errors),
        "trust_note": TRUST_NOTE,
    }
    return AngleBStageResult(
        passed=vres.passed,
        dropped=vres.dropped,
        verdict=angle_b["verdict"],
        score_total=angle_b["score_total"],
        min_score=vres.min_score,
        receipt_path=receipt_path,
        summary=angle_b["summary"],
        reviewer_model=receipt["reviewer_model"],
        vetoes=list(vres.vetoes),
        blocking_issues=list(vres.blocking_issues),
        subtraction_suggestions=list(vres.subtraction_suggestions),
        verify_errors=list(vres.errors),
        payload=payload,
        usage=stage_usage,
        effective_max=vres.effective_max,
        nits=vres.nits,
        scores=vres.scores,
    )


def make_default_stage_runners() -> StageRunners:
    return StageRunners(
        triage_fn=_run_triage_stage,
        review_fn=_run_review_stage,
        angle_b_fn=_run_angle_b_stage,
    )


class _PolicyBlockedError(RuntimeError):
    """Repository policy blocks this run before anything is written."""


def _enforce_contribution_policy(cfg: Config) -> None:
    if cfg.ai_policy.contribution == "forbidden":
        raise _PolicyBlockedError(
            f"AI_CONTRIBUTION_FORBIDDEN: {CONTRIBUTION_FORBIDDEN_MESSAGE}"
        )


def _validate_adapter_model_compat(role: str, agent: str, model: str | None) -> None:
    if agent not in ADAPTERS or not model:
        return
    known_families = {a.family for a in ADAPTERS.values()}
    model_fam = extract_model_family(model)
    if model_fam and model_fam in known_families and model_fam != ADAPTERS[agent].family:
        raise PipelineError(
            f"--{role}-model {model!r} (family {model_fam!r}) is incompatible with "
            f"--{role}-agent {agent!r} (family {ADAPTERS[agent].family!r})"
        )


def _has_reusable_worktree(state: RunState) -> bool:
    if not state.worktree_path or not state.branch_name or not os.path.isdir(state.worktree_path):
        return False
    try:
        return (
            get_repo_root(state.worktree_path) == os.path.realpath(state.worktree_path)
            and get_symbolic_head(state.worktree_path) == f"refs/heads/{state.branch_name}"
        )
    except GitError:
        return False


def _sha256_file(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError as exc:
        raise PipelineError(f"Unable to read config file {path}: {exc}") from exc


def _saved_opt_str(saved_opts: dict[str, Any], key: str) -> str | None:
    val = saved_opts.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise PipelineError(f"Invalid persisted run_options[{key!r}]: expected string or null")
    return val


def _validate_agent_choice(role: str, agent: str) -> None:
    if agent not in AGENT_CHOICES:
        raise PipelineError(f"Invalid --{role}-agent {agent!r}; expected one of {', '.join(AGENT_CHOICES)}")


def _prepare_run(args: argparse.Namespace) -> tuple[RunState, RunOptions, Config]:
    if args.max_rounds is not None and (args.max_rounds < MIN_RUN_ROUNDS or args.max_rounds > MAX_RUN_ROUNDS):
        raise PipelineError(f"--max-rounds must be between {MIN_RUN_ROUNDS} and {MAX_RUN_ROUNDS}, got {args.max_rounds}")
    if args.timeout <= 0:
        raise PipelineError("--timeout must be a positive number of seconds")
    if args.cmd_timeout <= 0:
        raise PipelineError("--cmd-timeout must be a positive number of seconds")
    if args.no_hydrate and args.hydrate_max_bytes is not None:
        raise PipelineError("Cannot combine --no-hydrate and --hydrate-max-bytes")
    if args.hydrate_max_bytes is not None and args.hydrate_max_bytes < 0:
        raise PipelineError("--hydrate-max-bytes must be a non-negative integer")
    if args.max_tokens is not None and args.max_tokens <= 0:
        raise PipelineError("--max-tokens must be a positive integer")
    if args.max_cost_usd is not None and (
        math.isnan(args.max_cost_usd) or math.isinf(args.max_cost_usd) or args.max_cost_usd <= 0
    ):
        raise PipelineError("--max-cost-usd must be a positive number")
    if args.no_max_cost_usd and args.max_cost_usd is not None:
        raise PipelineError("Cannot combine --no-max-cost-usd and --max-cost-usd")
    if args.config is not None and args.no_config:
        raise PipelineError("Cannot combine --config and --no-config")
    if args.coder_retry_model is not None and (
        not args.coder_retry_model.strip()
        or args.coder_retry_model.startswith("-")
        or any(c.isspace() for c in args.coder_retry_model)
        or is_placeholder_model(args.coder_retry_model)
    ):
        raise PipelineError(
            f"Invalid --coder-retry-model {args.coder_retry_model!r}: expected a real non-placeholder model id without whitespace or a leading '-'"
        )

    sources = [bool(args.brief), bool(args.issue), bool(args.resume)]
    if sum(sources) != 1:
        raise PipelineError("Specify exactly one input: --brief <path>, --issue <github-issue-url>, or --resume <state-path>")

    if args.resume:
        state_dir, state = load_state(args.resume)
        saved_opts = state.run_options

        saved_coder_agent = _saved_opt_str(saved_opts, "coder_agent")
        saved_coder_cmd = _saved_opt_str(saved_opts, "coder_cmd")
        saved_coder_model = _saved_opt_str(saved_opts, "coder_model")
        saved_reviewer_agent = _saved_opt_str(saved_opts, "reviewer_agent")
        saved_reviewer_cmd = _saved_opt_str(saved_opts, "reviewer_cmd")
        saved_reviewer_model = _saved_opt_str(saved_opts, "reviewer_model")
        saved_triage_agent = _saved_opt_str(saved_opts, "triage_agent")
        saved_triage_cmd = _saved_opt_str(saved_opts, "triage_cmd")
        saved_triage_model = _saved_opt_str(saved_opts, "triage_model")
        saved_angle_b_agent = _saved_opt_str(saved_opts, "angle_b_agent")
        saved_angle_b_cmd = _saved_opt_str(saved_opts, "angle_b_cmd")
        saved_angle_b_model = _saved_opt_str(saved_opts, "angle_b_model")
        saved_review_lane = _saved_opt_str(saved_opts, "review_lane")
        saved_coder_retry_agent = _saved_opt_str(saved_opts, "coder_retry_agent")
        saved_coder_retry_cmd = _saved_opt_str(saved_opts, "coder_retry_cmd")
        saved_coder_retry_model = _saved_opt_str(saved_opts, "coder_retry_model")

        coder_agent = args.coder_agent if args.coder_agent is not None else (saved_coder_agent or "auto")
        if args.coder_cmd is not None:
            coder_cmd = args.coder_cmd
        elif args.coder_agent is not None and args.coder_agent != "custom":
            coder_cmd = None
        else:
            coder_cmd = saved_coder_cmd
        coder_model = args.coder_model if args.coder_model is not None else saved_coder_model

        reviewer_agent = args.reviewer_agent if args.reviewer_agent is not None else (saved_reviewer_agent or "auto")
        if args.reviewer_cmd is not None:
            reviewer_cmd = args.reviewer_cmd
        elif args.reviewer_agent is not None and args.reviewer_agent != "custom":
            reviewer_cmd = None
        else:
            reviewer_cmd = saved_reviewer_cmd
        reviewer_model = args.reviewer_model if args.reviewer_model is not None else saved_reviewer_model

        if args.triage_agent is not None:
            triage_agent = args.triage_agent
        elif saved_triage_agent is not None and args.reviewer_agent is None:
            triage_agent = saved_triage_agent
        else:
            triage_agent = reviewer_agent

        if args.triage_cmd is not None:
            triage_cmd = args.triage_cmd
        elif args.triage_agent is not None:
            triage_cmd = None
        elif args.reviewer_agent is not None or args.reviewer_cmd is not None:
            triage_cmd = reviewer_cmd
        elif saved_triage_agent is not None or saved_triage_cmd is not None:
            triage_cmd = saved_triage_cmd
        else:
            triage_cmd = reviewer_cmd

        if args.triage_model is not None:
            triage_model = args.triage_model
        elif args.triage_agent is None and args.reviewer_model is None and "triage_model" in saved_opts:
            triage_model = saved_triage_model
        elif triage_agent == reviewer_agent or triage_agent == "auto":
            triage_model = reviewer_model
        elif triage_agent in ADAPTERS and reviewer_model:
            rev_fam = extract_model_family(reviewer_model)
            triage_model = reviewer_model if rev_fam == ADAPTERS[triage_agent].family else None
        else:
            triage_model = None

        if args.angle_b_agent is not None:
            angle_b_agent = args.angle_b_agent
        elif saved_angle_b_agent is not None and args.reviewer_agent is None:
            angle_b_agent = saved_angle_b_agent
        else:
            angle_b_agent = reviewer_agent

        if args.angle_b_cmd is not None:
            angle_b_cmd = args.angle_b_cmd
        elif args.angle_b_agent == "custom" and reviewer_agent == "custom":
            angle_b_cmd = reviewer_cmd
        elif args.angle_b_agent is not None:
            angle_b_cmd = None
        elif args.reviewer_agent is not None or args.reviewer_cmd is not None:
            angle_b_cmd = reviewer_cmd
        elif saved_angle_b_agent is not None or saved_angle_b_cmd is not None:
            angle_b_cmd = saved_angle_b_cmd
        else:
            angle_b_cmd = reviewer_cmd

        if args.angle_b_model is not None:
            angle_b_model = args.angle_b_model
        elif args.angle_b_agent is None and args.reviewer_model is None and "angle_b_model" in saved_opts:
            angle_b_model = saved_angle_b_model
        elif angle_b_agent == reviewer_agent or angle_b_agent == "auto":
            angle_b_model = reviewer_model
        elif angle_b_agent in ADAPTERS and reviewer_model:
            rev_fam = extract_model_family(reviewer_model)
            angle_b_model = reviewer_model if rev_fam == ADAPTERS[angle_b_agent].family else None
        else:
            angle_b_model = None

        coder_retry_agent_arg = (
            args.coder_retry_agent
            if args.coder_retry_agent is not None
            else (saved_coder_retry_agent if args.coder_agent is None else None)
        )
        if args.coder_retry_cmd is not None:
            coder_retry_cmd_arg: str | None = args.coder_retry_cmd
        elif args.coder_retry_agent is not None and args.coder_retry_agent != "custom":
            coder_retry_cmd_arg = None
        elif args.coder_agent is not None and args.coder_retry_agent is None:
            coder_retry_cmd_arg = None
        else:
            coder_retry_cmd_arg = saved_coder_retry_cmd
        coder_retry_model_arg = (
            args.coder_retry_model.strip()
            if args.coder_retry_model is not None
            else saved_coder_retry_model
        )
        effective_review_lane_arg = (
            args.review_lane if args.review_lane is not None else saved_review_lane
        )

        _validate_agent_choice("coder", coder_agent)
        _validate_agent_choice("reviewer", reviewer_agent)
        _validate_agent_choice("triage", triage_agent)
        _validate_agent_choice("angle-b", angle_b_agent)
        _validate_agent_cmd_pair("coder", coder_agent, coder_cmd)
        _validate_agent_cmd_pair("reviewer", reviewer_agent, reviewer_cmd)
        _validate_agent_cmd_pair("triage", triage_agent, triage_cmd)
        _validate_agent_cmd_pair("angle-b", angle_b_agent, angle_b_cmd)
        _validate_adapter_model_compat("coder", coder_agent, coder_model)
        _validate_adapter_model_compat("reviewer", reviewer_agent, reviewer_model)
        _validate_adapter_model_compat("triage", triage_agent, triage_model)
        _validate_adapter_model_compat("angle-b", angle_b_agent, angle_b_model)

        effective_allow_same_model = (
            args.allow_same_model if args.allow_same_model is not None else bool(saved_opts.get("allow_same_model", False))
        )
        het_err = check_heterogeneity(
            coder_model,
            reviewer_model,
            allow_same_model=effective_allow_same_model,
        )
        if het_err:
            raise PipelineError(het_err)
        ab_het = check_heterogeneity(
            coder_model,
            angle_b_model,
            allow_same_model=effective_allow_same_model,
            coder_label="--coder-model",
            reviewer_label="--angle-b-model",
        )
        if ab_het:
            raise PipelineError(ab_het)

        expected_repo = args.repo if args.repo != "." else None
        effective_skip_repro = bool(args.skip_repro) or bool(saved_opts.get("skip_repro", False))
        effective_skip_triage = bool(args.skip_triage) or bool(saved_opts.get("skip_triage", False))
        effective_verify_baseline = bool(args.verify_baseline) or bool(saved_opts.get("verify_baseline", False))
        effective_repro_cmd = args.repro_cmd if args.repro_cmd is not None else saved_opts.get("repro_cmd")
        validate_resumable_state(state, expected_repo_root=expected_repo, allow_missing_repro=effective_skip_repro)
        validate_off_repo_dir(state.repo_root, state_dir, "--state-dir")
        worktree_dir = state.worktree_path or (
            validate_off_repo_dir(state.repo_root, args.worktree_dir, "--worktree-dir")
            if args.worktree_dir
            else os.path.join(state_dir, "worktree")
        )
        resume_phase = effective_resume_phase(state)
        branch_name = state.branch_name or args.branch or default_branch_name(state.brief.title, state.run_id)
        if resume_phase in ("init", "triaged") and not _has_reusable_worktree(state):
            branch_name = validate_branch_name(state.repo_root, branch_name)
            if branch_exists(state.repo_root, branch_name):
                raise PipelineError(f"Target branch already exists: {branch_name!r}; choose a different --branch")
            if os.path.lexists(worktree_dir):
                raise PipelineError(f"Worktree path already exists: {worktree_dir}; choose a different --worktree-dir")

        if args.no_config:
            effective_no_config = True
            effective_config_path: str | None = None
            effective_config_sha256: str | None = None
        elif args.config is not None:
            effective_no_config = False
            resolved_cfg = os.path.realpath(args.config)
            if not os.path.isfile(resolved_cfg):
                raise ConfigError(f"Config file not found: {args.config}")
            effective_config_path = resolved_cfg
            effective_config_sha256 = _sha256_file(resolved_cfg)
        else:
            effective_no_config = bool(saved_opts.get("no_config", False))
            saved_cfg_path = _saved_opt_str(saved_opts, "config_path")
            saved_cfg_sha = _saved_opt_str(saved_opts, "config_sha256")
            if effective_no_config:
                effective_config_path = None
                effective_config_sha256 = None
            elif saved_cfg_path:
                if not os.path.isfile(saved_cfg_path):
                    raise PipelineError(f"Persisted --config file is missing: {saved_cfg_path}")
                actual_cfg_sha = _sha256_file(saved_cfg_path)
                if saved_cfg_sha and actual_cfg_sha != saved_cfg_sha:
                    raise PipelineError(
                        f"Persisted --config file changed since checkpoint ({saved_cfg_path}); pass --config explicitly to override"
                    )
                effective_config_path = saved_cfg_path
                effective_config_sha256 = actual_cfg_sha
            else:
                effective_config_path = None
                effective_config_sha256 = None

        effective_profile_override = (
            args.profile
            if args.profile is not None
            else (None if args.config is not None else saved_opts.get("profile"))
        )
        effective_mode = args.mode if args.mode is not None else str(saved_opts.get("mode") or "contributor")
        effective_test_cmd = args.test_cmd if args.test_cmd is not None else saved_opts.get("test_cmd")
        saved_setup_present = "setup_cmd" in saved_opts
        saved_setup_cmd = _saved_opt_str(saved_opts, "setup_cmd")
        if args.setup_cmd is not None:
            effective_setup_cmd_arg: str | None = args.setup_cmd.strip()
        elif saved_setup_present:
            effective_setup_cmd_arg = (saved_setup_cmd or "").strip()
        else:
            effective_setup_cmd_arg = None
        saved_complexity_tier = _saved_opt_str(saved_opts, "complexity_tier")
        effective_issue_policy_arg = args.issue_policy if args.issue_policy is not None else saved_opts.get("issue_policy")
        effective_confirmed_issue = (
            args.confirmed_issue if args.confirmed_issue is not None else bool(saved_opts.get("confirmed_issue", False))
        )
        effective_allow_repro_edit = (
            args.allow_repro_edit if args.allow_repro_edit is not None else bool(saved_opts.get("allow_repro_edit", False))
        )
        effective_keep_worktree = (
            args.keep_worktree if args.keep_worktree is not None else bool(saved_opts.get("keep_worktree", True))
        )
        effective_cleanup_on_drop = (
            args.cleanup_on_drop if args.cleanup_on_drop is not None else bool(saved_opts.get("cleanup_on_drop", True))
        )
        saved_max_rounds = saved_opts.get("max_rounds")
        effective_max_rounds_arg = (
            args.max_rounds
            if args.max_rounds is not None
            else (saved_max_rounds if isinstance(saved_max_rounds, int) and not isinstance(saved_max_rounds, bool) else None)
        )
        saved_hydrate = saved_opts.get("hydrate_max_bytes")
        if args.no_hydrate:
            effective_hydrate_arg: int | None = 0
        elif args.hydrate_max_bytes is not None:
            effective_hydrate_arg = args.hydrate_max_bytes
        elif isinstance(saved_hydrate, int) and not isinstance(saved_hydrate, bool):
            effective_hydrate_arg = saved_hydrate
        else:
            effective_hydrate_arg = None
        # A saved null means "explicitly uncapped"; only an absent key inherits the config cap.
        saved_max_tokens_present = "max_tokens" in saved_opts
        saved_max_cost_present = "max_cost_usd" in saved_opts
        saved_max_tokens = saved_opts.get("max_tokens")
        effective_max_tokens_arg: int | None = (
            args.max_tokens
            if args.max_tokens is not None
            else (saved_max_tokens if isinstance(saved_max_tokens, int) and not isinstance(saved_max_tokens, bool) else None)
        )
        saved_test_cmd = _saved_opt_str(saved_opts, "test_cmd")
        saved_repro_cmd = _saved_opt_str(saved_opts, "repro_cmd")
        if effective_resume_phase(state) == "verified":
            expected_v_test = saved_test_cmd if saved_test_cmd is not None else state.brief.test_cmd
            if args.test_cmd is not None and args.test_cmd != expected_v_test:
                raise PipelineError(
                    f"Cannot resume verified checkpoint: --test-cmd mismatch "
                    f"(live={args.test_cmd!r} != checkpoint={expected_v_test!r})"
                )
            expected_v_repro = state.repro_command or saved_repro_cmd or state.brief.repro_cmd
            if args.repro_cmd is not None and args.repro_cmd != expected_v_repro:
                raise PipelineError(
                    f"Cannot resume verified checkpoint: --repro-cmd mismatch "
                    f"(live={args.repro_cmd!r} != checkpoint={expected_v_repro!r})"
                )
        elif isinstance(state.pending_round, dict) and state.pending_round.get("substage") in (
            "fix_committed",
            "angle_a_passed",
        ):
            pr = state.pending_round
            if args.test_cmd is not None:
                expected_p_test = pr.get("test_cmd") if "test_cmd" in pr else None
                if args.test_cmd != expected_p_test:
                    raise PipelineError(
                        f"Cannot resume pending round checkpoint: --test-cmd mismatch "
                        f"(live={args.test_cmd!r} != checkpoint={expected_p_test!r})"
                    )
            if args.repro_cmd is not None:
                expected_p_repro = pr.get("repro_command") if "repro_command" in pr else None
                if args.repro_cmd != expected_p_repro:
                    raise PipelineError(
                        f"Cannot resume pending round checkpoint: --repro-cmd mismatch "
                        f"(live={args.repro_cmd!r} != checkpoint={expected_p_repro!r})"
                    )
        saved_max_cost = saved_opts.get("max_cost_usd")
        cost_telemetry_stop = (
            "cost telemetry unavailable" in (state.stop_reason or "").lower()
            or (
                saved_max_cost is not None
                and bool(state.usage_ledger)
                and any(e.cost_usd is None for e in state.usage_ledger)
            )
        )
        clear_max_cost_usd = bool(args.no_max_cost_usd) or (
            args.max_cost_usd is None and args.max_tokens is not None and cost_telemetry_stop
        )
        effective_max_cost_arg: float | None = (
            None
            if clear_max_cost_usd
            else (
                args.max_cost_usd
                if args.max_cost_usd is not None
                else (float(saved_max_cost) if isinstance(saved_max_cost, (int, float)) and not isinstance(saved_max_cost, bool) else None)
            )
        )
        saved_repro_files = saved_opts.get("repro_files")
        effective_repro_files = (
            tuple(args.repro_file)
            if args.repro_file
            else (
                tuple(x for x in saved_repro_files if isinstance(x, str))
                if isinstance(saved_repro_files, list)
                else ()
            )
        )
    else:
        coder_agent = args.coder_agent or "auto"
        coder_cmd = args.coder_cmd
        coder_model = args.coder_model
        reviewer_agent = args.reviewer_agent or "auto"
        reviewer_cmd = args.reviewer_cmd
        reviewer_model = args.reviewer_model
        triage_agent = args.triage_agent or reviewer_agent
        triage_cmd = args.triage_cmd if args.triage_agent is not None or args.triage_cmd is not None else reviewer_cmd
        if args.triage_model is not None:
            triage_model = args.triage_model
        elif args.triage_agent is None or triage_agent == reviewer_agent or triage_agent == "auto":
            triage_model = reviewer_model
        elif triage_agent in ADAPTERS and reviewer_model:
            rev_fam = extract_model_family(reviewer_model)
            triage_model = reviewer_model if rev_fam == ADAPTERS[triage_agent].family else None
        else:
            triage_model = None

        angle_b_agent = args.angle_b_agent or reviewer_agent
        if args.angle_b_cmd is not None:
            angle_b_cmd = args.angle_b_cmd
        elif angle_b_agent == "custom" and reviewer_agent == "custom":
            angle_b_cmd = reviewer_cmd
        elif args.angle_b_agent is not None:
            angle_b_cmd = None
        else:
            angle_b_cmd = reviewer_cmd
        if args.angle_b_model is not None:
            angle_b_model = args.angle_b_model
        elif args.angle_b_agent is None or angle_b_agent == reviewer_agent or angle_b_agent == "auto":
            angle_b_model = reviewer_model
        elif angle_b_agent in ADAPTERS and reviewer_model:
            rev_fam = extract_model_family(reviewer_model)
            angle_b_model = reviewer_model if rev_fam == ADAPTERS[angle_b_agent].family else None
        else:
            angle_b_model = None

        coder_retry_agent_arg = args.coder_retry_agent
        coder_retry_cmd_arg = args.coder_retry_cmd
        coder_retry_model_arg = args.coder_retry_model.strip() if args.coder_retry_model is not None else None
        effective_review_lane_arg = args.review_lane

        _validate_agent_cmd_pair("coder", coder_agent, coder_cmd)
        _validate_agent_cmd_pair("reviewer", reviewer_agent, reviewer_cmd)
        _validate_agent_cmd_pair("triage", triage_agent, triage_cmd)
        _validate_agent_cmd_pair("angle-b", angle_b_agent, angle_b_cmd)
        _validate_adapter_model_compat("coder", coder_agent, coder_model)
        _validate_adapter_model_compat("reviewer", reviewer_agent, reviewer_model)
        _validate_adapter_model_compat("triage", triage_agent, triage_model)
        _validate_adapter_model_compat("angle-b", angle_b_agent, angle_b_model)

        effective_allow_same_model = bool(args.allow_same_model)
        het_err = check_heterogeneity(
            coder_model,
            reviewer_model,
            allow_same_model=effective_allow_same_model,
        )
        if het_err:
            raise PipelineError(het_err)
        ab_het = check_heterogeneity(
            coder_model,
            angle_b_model,
            allow_same_model=effective_allow_same_model,
            coder_label="--coder-model",
            reviewer_label="--angle-b-model",
        )
        if ab_het:
            raise PipelineError(ab_het)
        if coder_retry_model_arg is not None:
            r_het = check_heterogeneity(
                coder_retry_model_arg,
                reviewer_model,
                allow_same_model=effective_allow_same_model,
                coder_label="--coder-retry-model",
                reviewer_label="--reviewer-model",
            )
            if r_het:
                raise PipelineError(r_het)
            r_ab_het = check_heterogeneity(
                coder_retry_model_arg,
                angle_b_model,
                allow_same_model=effective_allow_same_model,
                coder_label="--coder-retry-model",
                reviewer_label="--angle-b-model",
            )
            if r_ab_het:
                raise PipelineError(r_ab_het)

        effective_no_config = bool(args.no_config)
        if effective_no_config or args.config is None:
            effective_config_path = None
            effective_config_sha256 = None
        else:
            resolved_cfg = os.path.realpath(args.config)
            if not os.path.isfile(resolved_cfg):
                raise ConfigError(f"Config file not found: {args.config}")
            effective_config_path = resolved_cfg
            effective_config_sha256 = _sha256_file(resolved_cfg)

        repo_root = get_repo_root(args.repo)
        base_ref = detect_base_ref(repo_root, args.base)
        base_sha = resolve_commit_sha(repo_root, base_ref)
        brief = (
            load_brief_file(args.brief, repo_root=repo_root)
            if args.brief
            else fetch_github_issue(args.issue, repo_root=repo_root)
        )
        run_id = generate_run_id(brief.title)
        state_dir = (
            validate_off_repo_dir(repo_root, args.state_dir, "--state-dir")
            if args.state_dir
            else default_state_dir(repo_root, run_id)
        )
        if os.path.exists(os.path.join(state_dir, STATE_FILENAME)):
            raise PipelineError(
                f"State directory already contains a checkpoint ({os.path.join(state_dir, STATE_FILENAME)}); "
                f"use --resume {state_dir} to resume or specify a fresh --state-dir"
            )
        worktree_dir = (
            validate_off_repo_dir(repo_root, args.worktree_dir, "--worktree-dir")
            if args.worktree_dir
            else os.path.join(state_dir, "worktree")
        )
        branch_name = validate_branch_name(repo_root, args.branch or default_branch_name(brief.title, run_id))
        if branch_exists(repo_root, branch_name):
            raise PipelineError(f"Target branch already exists: {branch_name!r}; choose a different --branch")
        if os.path.lexists(worktree_dir):
            raise PipelineError(f"Worktree path already exists: {worktree_dir}; choose a different --worktree-dir")

        state = RunState(
            run_id=run_id,
            repo_root=repo_root,
            base_ref=base_ref,
            base_sha=base_sha,
            brief=brief,
            phase="init",
        )
        effective_profile_override = args.profile
        effective_mode = args.mode if args.mode is not None else "contributor"
        effective_test_cmd = args.test_cmd
        effective_setup_cmd_arg = args.setup_cmd.strip() if args.setup_cmd is not None else None
        saved_complexity_tier = None
        effective_issue_policy_arg = args.issue_policy
        effective_confirmed_issue = bool(args.confirmed_issue)
        effective_allow_repro_edit = bool(args.allow_repro_edit)
        effective_keep_worktree = True if args.keep_worktree is None else bool(args.keep_worktree)
        effective_cleanup_on_drop = True if args.cleanup_on_drop is None else bool(args.cleanup_on_drop)
        effective_max_rounds_arg = args.max_rounds
        effective_hydrate_arg = 0 if args.no_hydrate else args.hydrate_max_bytes
        saved_max_tokens_present = False
        saved_max_cost_present = False
        effective_max_tokens_arg = args.max_tokens
        clear_max_cost_usd = bool(args.no_max_cost_usd)
        effective_max_cost_arg = None if clear_max_cost_usd else args.max_cost_usd
        effective_repro_files = tuple(args.repro_file or ())
        effective_repro_cmd = args.repro_cmd
        effective_skip_triage = bool(args.skip_triage)
        effective_skip_repro = bool(args.skip_repro)
        effective_verify_baseline = bool(args.verify_baseline)

    for raw_rf in effective_repro_files:
        norm_rf = raw_rf.strip().replace("\\", "/")
        while norm_rf.startswith("./"):
            norm_rf = norm_rf[2:]
        if not norm_rf or norm_rf.startswith("/") or ".." in norm_rf.split("/"):
            raise PipelineError(f"Invalid --repro-file path (must be repo-relative without '..'): {raw_rf!r}")

    cfg = load_config(
        state.repo_root,
        base_ref=state.base_ref,
        config_path=effective_config_path,
        profile_override=effective_profile_override,
        no_config=effective_no_config,
    )
    _enforce_contribution_policy(cfg)
    effective_max_rounds = effective_max_rounds_arg if effective_max_rounds_arg is not None else cfg.run.max_rounds
    effective_issue_policy = effective_issue_policy_arg if effective_issue_policy_arg is not None else cfg.run.issue_policy
    effective_setup_cmd = (
        effective_setup_cmd_arg if effective_setup_cmd_arg is not None else cfg.run.setup_cmd.strip()
    )
    effective_hydrate_max_bytes = (
        effective_hydrate_arg if effective_hydrate_arg is not None else cfg.run.hydrate_max_bytes
    )
    effective_max_tokens = (
        effective_max_tokens_arg
        if (effective_max_tokens_arg is not None or saved_max_tokens_present)
        else cfg.run.max_tokens
    )
    effective_max_cost_usd = (
        None
        if clear_max_cost_usd
        else (
            effective_max_cost_arg
            if (effective_max_cost_arg is not None or saved_max_cost_present)
            else cfg.run.max_cost_usd
        )
    )
    effective_review_lane = (
        effective_review_lane_arg if effective_review_lane_arg is not None else cfg.run.review_lane
    )
    if effective_review_lane not in VALID_REVIEW_LANES:
        raise PipelineError(
            f"Invalid --review-lane {effective_review_lane!r}; expected one of {', '.join(VALID_REVIEW_LANES)}"
        )

    cfg_retry_model = cfg.run.coder_retry_model.strip() or None
    effective_coder_retry_model: str | None = (
        coder_retry_model_arg if coder_retry_model_arg is not None else cfg_retry_model
    )
    if effective_coder_retry_model is not None and (
        not effective_coder_retry_model
        or effective_coder_retry_model.startswith("-")
        or any(c.isspace() for c in effective_coder_retry_model)
        or is_placeholder_model(effective_coder_retry_model)
    ):
        raise PipelineError(
            f"Invalid --coder-retry-model {effective_coder_retry_model!r}: expected a real non-placeholder model id without whitespace or a leading '-'"
        )

    retry_configured = bool(
        effective_coder_retry_model
        or coder_retry_agent_arg is not None
        or coder_retry_cmd_arg is not None
    )
    if retry_configured:
        if coder_retry_agent_arg is not None:
            effective_coder_retry_agent: str | None = coder_retry_agent_arg
        elif coder_agent in ADAPTERS and effective_coder_retry_model:
            known_fams = {a.family for a in ADAPTERS.values()}
            rm_fam = extract_model_family(effective_coder_retry_model)
            effective_coder_retry_agent = (
                "auto" if (rm_fam in known_fams and rm_fam != ADAPTERS[coder_agent].family) else coder_agent
            )
        else:
            effective_coder_retry_agent = coder_agent

        if coder_retry_cmd_arg is not None:
            effective_coder_retry_cmd: str | None = coder_retry_cmd_arg
        elif effective_coder_retry_agent == "custom" and coder_agent == "custom":
            effective_coder_retry_cmd = coder_cmd
        elif coder_retry_agent_arg is not None:
            effective_coder_retry_cmd = None
        else:
            effective_coder_retry_cmd = None

        _validate_agent_choice("coder-retry", effective_coder_retry_agent)
        _validate_agent_cmd_pair("coder-retry", effective_coder_retry_agent, effective_coder_retry_cmd)
        retry_check_model = effective_coder_retry_model or coder_model
        _validate_adapter_model_compat("coder-retry", effective_coder_retry_agent, retry_check_model)
        retry_het = check_heterogeneity(
            retry_check_model,
            reviewer_model,
            allow_same_model=effective_allow_same_model,
            coder_label="--coder-retry-model",
            reviewer_label="--reviewer-model",
        )
        if retry_het:
            raise PipelineError(retry_het)
        retry_ab_het = check_heterogeneity(
            retry_check_model,
            angle_b_model,
            allow_same_model=effective_allow_same_model,
            coder_label="--coder-retry-model",
            reviewer_label="--angle-b-model",
        )
        if retry_ab_het:
            raise PipelineError(retry_ab_het)
    else:
        effective_coder_retry_agent = None
        effective_coder_retry_cmd = None
        effective_coder_retry_model = None

    state.run_options = {
        "config_path": effective_config_path,
        "config_sha256": effective_config_sha256,
        "no_config": effective_no_config,
        "coder_agent": coder_agent,
        "coder_cmd": coder_cmd,
        "coder_model": coder_model,
        "coder_retry_agent": effective_coder_retry_agent,
        "coder_retry_cmd": effective_coder_retry_cmd,
        "coder_retry_model": effective_coder_retry_model,
        "reviewer_agent": reviewer_agent,
        "reviewer_cmd": reviewer_cmd,
        "reviewer_model": reviewer_model,
        "review_lane": effective_review_lane,
        "angle_b_agent": angle_b_agent,
        "angle_b_cmd": angle_b_cmd,
        "angle_b_model": angle_b_model,
        "triage_agent": triage_agent,
        "triage_cmd": triage_cmd,
        "triage_model": triage_model,
        "test_cmd": effective_test_cmd,
        "repro_cmd": effective_repro_cmd,
        "setup_cmd": effective_setup_cmd,
        "hydrate_max_bytes": effective_hydrate_max_bytes,
        "max_tokens": effective_max_tokens,
        "max_cost_usd": effective_max_cost_usd,
        "profile": cfg.profile,
        "mode": effective_mode,
        "max_rounds": effective_max_rounds,
        "issue_policy": effective_issue_policy,
        "confirmed_issue": effective_confirmed_issue,
        "allow_repro_edit": effective_allow_repro_edit,
        "allow_same_model": effective_allow_same_model,
        "keep_worktree": effective_keep_worktree,
        "cleanup_on_drop": effective_cleanup_on_drop,
        "skip_triage": effective_skip_triage,
        "skip_repro": effective_skip_repro,
        "verify_baseline": effective_verify_baseline,
        "repro_files": list(effective_repro_files),
    }
    if saved_complexity_tier is not None:
        state.run_options["complexity_tier"] = saved_complexity_tier

    options = RunOptions(
        repo_root=state.repo_root,
        base_ref=state.base_ref,
        profile=cfg.profile,
        mode=effective_mode,
        config_path=effective_config_path,
        no_config=effective_no_config,
        coder_agent=coder_agent,
        coder_cmd=coder_cmd,
        coder_model=coder_model,
        reviewer_agent=reviewer_agent,
        reviewer_cmd=reviewer_cmd,
        reviewer_model=reviewer_model,
        triage_agent=triage_agent,
        triage_cmd=triage_cmd,
        triage_model=triage_model,
        repro_cmd=effective_repro_cmd,
        test_cmd=effective_test_cmd,
        max_rounds=effective_max_rounds,
        timeout=args.timeout,
        cmd_timeout=args.cmd_timeout,
        state_dir=state_dir,
        worktree_dir=worktree_dir,
        branch_name=branch_name,
        skip_triage=effective_skip_triage,
        skip_repro=effective_skip_repro,
        allow_same_model=effective_allow_same_model,
        allow_repro_edit=effective_allow_repro_edit,
        keep_worktree=effective_keep_worktree,
        cleanup_on_drop=effective_cleanup_on_drop,
        verify_baseline=effective_verify_baseline,
        confirmed_issue=effective_confirmed_issue,
        issue_policy=effective_issue_policy,
        repro_files=effective_repro_files,
        setup_cmd=effective_setup_cmd,
        hydrate_max_bytes=effective_hydrate_max_bytes,
        max_tokens=effective_max_tokens,
        max_cost_usd=effective_max_cost_usd,
        review_lane=effective_review_lane,
        angle_b_agent=angle_b_agent,
        angle_b_cmd=angle_b_cmd,
        angle_b_model=angle_b_model,
        coder_retry_agent=effective_coder_retry_agent,
        coder_retry_cmd=effective_coder_retry_cmd,
        coder_retry_model=effective_coder_retry_model,
    )

    active_phase = effective_resume_phase(state)
    if not args.dry_run and active_phase != "verified":
        if not options.skip_triage and active_phase == "init":
            resolve_agent(
                options.triage_agent,
                options.triage_cmd,
                options.triage_model,
                options.coder_model,
                instruction=TRIAGE_GEMINI_INSTRUCTION,
            )
        resolve_coding_agent(
            options.coder_agent,
            options.coder_cmd,
            options.coder_model,
            avoid_model=options.reviewer_model,
        )
        if retry_configured:
            resolve_coding_agent(
                options.coder_retry_agent or options.coder_agent,
                options.coder_retry_cmd,
                options.coder_retry_model or options.coder_model,
                avoid_model=options.reviewer_model,
            )
        resolve_agent(
            options.reviewer_agent,
            options.reviewer_cmd,
            options.reviewer_model,
            options.coder_model,
            instruction=GEMINI_INSTRUCTION,
        )
        if (
            options.review_lane != "fast"
            or args.angle_b_agent is not None
            or args.angle_b_cmd is not None
            or args.angle_b_model is not None
        ):
            resolve_agent(
                options.angle_b_agent or options.reviewer_agent,
                options.angle_b_cmd,
                options.angle_b_model,
                options.coder_model,
                instruction=ANGLE_B_GEMINI_INSTRUCTION,
            )

    return state, options, cfg


def _run_pipeline_cli(args: argparse.Namespace, state_dir_box: list[str]) -> int:
    state, options, cfg = _prepare_run(args)
    state_dir_box.append(options.state_dir)
    if args.dry_run:
        plan = build_dry_run_plan(state, options, cfg)
        print(json.dumps(plan, indent=2) if args.json else format_run_plan_human(plan))
        return 0

    result = run_pipeline(state, options, make_default_stage_runners())
    if args.json:
        payload = {
            "passed": result.exit_code == 0,
            "state_dir": result.state_dir,
            "state": result.state.to_dict(),
            "usage_summary": UsageLedger(result.state.usage_ledger).summary_dict(),
        }
        print(json.dumps(payload, indent=2))
    else:
        print(format_run_result_human(result.state, state_dir=result.state_dir))
    return result.exit_code


def run_pipeline_command(args: argparse.Namespace) -> int:
    state_dir_box: list[str] = []
    try:
        return _run_pipeline_cli(args, state_dir_box)
    except _PolicyBlockedError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        sdir = state_dir_box[-1] if state_dir_box else None
        if sdir and os.path.isfile(os.path.join(sdir, STATE_FILENAME)):
            print(
                f"Interrupted (SIGINT). Checkpoint saved; resume with: no-slop-pr run --resume {shlex.quote(sdir)}",
                file=sys.stderr,
            )
        else:
            print("Interrupted (SIGINT).", file=sys.stderr)
        return 130
    except (ConfigError, GitError, IntakeError, PipelineError, AgentError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
