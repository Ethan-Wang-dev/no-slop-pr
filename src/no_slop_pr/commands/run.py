"""CLI handler for `no-slop-pr run` Blueprint Bug-to-PR pipeline (Layer 2)."""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
import os
import shlex
import sys
from typing import Any

from no_slop_pr.agent_runner import TRUST_NOTE, resolve_agent, run_readonly_agent
from no_slop_pr.commands.review import (
    ReviewError,
    build_prompt as build_review_prompt,
    build_receipt,
    parse_agent_output as parse_review_output,
    validate_issue_author,
    write_receipt,
)
from no_slop_pr.commands.triage import (
    build_triage_prompt,
    evaluate_triage_policy,
    parse_triage_output,
)
from no_slop_pr.config import Config, ConfigError, MAX_RUN_ROUNDS, MIN_RUN_ROUNDS, load_config
from no_slop_pr.formatting import format_run_plan_human, format_run_result_human
from no_slop_pr.git_ops import GitError, detect_base_ref, get_repo_root, resolve_commit_sha, resolve_head_ref
from no_slop_pr.intake import fetch_github_issue, load_brief_file
from no_slop_pr.models import AgentError, IntakeError, PipelineError, RunState, TaskBrief
from no_slop_pr.pipeline import (
    ReviewStageResult,
    RunOptions,
    StageRunners,
    TriageStageResult,
    atomic_write_text,
    check_heterogeneity,
    default_branch_name,
    default_state_dir,
    format_brief_for_prompt,
    generate_run_id,
    is_issue_endorsed,
    load_state,
    run_pipeline,
    validate_off_repo_dir,
    validate_resumable_state,
)
from no_slop_pr.prompts import GEMINI_INSTRUCTION, TRIAGE_GEMINI_INSTRUCTION
from no_slop_pr.verify import verify_receipt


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
        phases.append("2. isolate (create off-repo git worktree on feature branch)")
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
        "reviewer_agent": options.reviewer_agent,
        "reviewer_model": options.reviewer_model,
        "triage_agent": options.triage_agent,
        "triage_model": options.triage_model,
        "repro_cmd": effective_repro,
        "test_cmd": effective_test,
        "max_rounds": options.max_rounds,
        "timeout": options.timeout,
        "cmd_timeout": options.cmd_timeout,
        "skip_triage": options.skip_triage,
        "skip_repro": options.skip_repro,
        "sanitization_notes": list(state.brief.raw_metadata.get("sanitization_notes", [])),
        "phases": _planned_phases(
            state.phase,
            skip_triage=options.skip_triage,
            skip_repro=options.skip_repro,
            has_repro_cmd=bool(effective_repro),
            has_test_cmd=bool(effective_test),
            max_rounds=options.max_rounds,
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
    prompt = build_triage_prompt(repo_root, idea, mode=options.mode, issue_url=endorsed_issue_url)
    adapter, argv = resolve_agent(
        options.triage_agent,
        options.triage_cmd,
        options.triage_model,
        options.coder_model,
        instruction=TRIAGE_GEMINI_INSTRUCTION,
    )
    output = run_readonly_agent(adapter, argv, prompt, repo_root, options.timeout, operation="triage")
    triage = parse_triage_output(output)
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
    receipt_path = atomic_write_text(os.path.join(state_dir, "triage.json"), json.dumps(payload, indent=2) + "\n")
    summary = triage["summary"]
    if triage["verdict"] == "GO" and errors:
        summary = f"{summary} (blocked: {', '.join(f.code for f in errors)})"
    return TriageStageResult(
        passed=passed,
        verdict=triage["verdict"],
        receipt_path=receipt_path,
        summary=summary,
        payload=payload,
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
    prompt = build_review_prompt(
        worktree_path,
        base_sha,
        head_label,
        head_sha,
        pr_body=pr_body,
        issue_url=endorsed_issue_url,
    )
    adapter, argv = resolve_agent(
        options.reviewer_agent,
        options.reviewer_cmd,
        options.reviewer_model,
        options.coder_model,
        instruction=GEMINI_INSTRUCTION,
    )
    output = run_readonly_agent(adapter, argv, prompt, worktree_path, options.timeout, operation="review")
    review = parse_review_output(output)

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
    )


def make_default_stage_runners() -> StageRunners:
    return StageRunners(triage_fn=_run_triage_stage, review_fn=_run_review_stage)


def _prepare_run(args: argparse.Namespace) -> tuple[RunState, RunOptions, Config]:
    if args.max_rounds is not None and (args.max_rounds < MIN_RUN_ROUNDS or args.max_rounds > MAX_RUN_ROUNDS):
        raise PipelineError(f"--max-rounds must be between {MIN_RUN_ROUNDS} and {MAX_RUN_ROUNDS}, got {args.max_rounds}")
    if args.timeout <= 0:
        raise PipelineError("--timeout must be a positive number of seconds")
    if args.cmd_timeout <= 0:
        raise PipelineError("--cmd-timeout must be a positive number of seconds")

    sources = [bool(args.brief), bool(args.issue), bool(args.resume)]
    if sum(sources) != 1:
        raise PipelineError("Specify exactly one input: --brief <path>, --issue <github-issue-url>, or --resume <state-path>")

    triage_agent = args.triage_agent or args.reviewer_agent
    triage_cmd = args.triage_cmd if args.triage_agent is not None or args.triage_cmd is not None else args.reviewer_cmd
    triage_model = args.triage_model if args.triage_model is not None else args.reviewer_model

    _validate_agent_cmd_pair("coder", args.coder_agent, args.coder_cmd)
    _validate_agent_cmd_pair("reviewer", args.reviewer_agent, args.reviewer_cmd)
    _validate_agent_cmd_pair("triage", triage_agent, triage_cmd)

    het_err = check_heterogeneity(
        args.coder_model,
        args.reviewer_model,
        allow_same_model=args.allow_same_model,
    )
    if het_err:
        raise PipelineError(het_err)

    if args.resume:
        state_dir, state = load_state(args.resume)
        expected_repo = args.repo if args.repo != "." else None
        validate_resumable_state(state, expected_repo_root=expected_repo, allow_missing_repro=args.skip_repro)
        validate_off_repo_dir(state.repo_root, state_dir, "--state-dir")
        worktree_dir = state.worktree_path or (
            validate_off_repo_dir(state.repo_root, args.worktree_dir, "--worktree-dir")
            if args.worktree_dir
            else os.path.join(state_dir, "worktree")
        )
        branch_name = state.branch_name or args.branch or default_branch_name(state.brief.title, state.run_id)
    else:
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
        worktree_dir = (
            validate_off_repo_dir(repo_root, args.worktree_dir, "--worktree-dir")
            if args.worktree_dir
            else os.path.join(state_dir, "worktree")
        )
        branch_name = args.branch or default_branch_name(brief.title, run_id)
        state = RunState(
            run_id=run_id,
            repo_root=repo_root,
            base_ref=base_ref,
            base_sha=base_sha,
            brief=brief,
            phase="init",
        )

    cfg = load_config(
        state.repo_root,
        base_ref=state.base_ref,
        config_path=args.config,
        profile_override=args.profile,
        no_config=args.no_config,
    )
    effective_max_rounds = args.max_rounds if args.max_rounds is not None else cfg.run.max_rounds
    effective_issue_policy = args.issue_policy if args.issue_policy is not None else cfg.run.issue_policy

    options = RunOptions(
        repo_root=state.repo_root,
        base_ref=state.base_ref,
        profile=cfg.profile,
        mode=args.mode,
        config_path=args.config,
        no_config=args.no_config,
        coder_agent=args.coder_agent,
        coder_cmd=args.coder_cmd,
        coder_model=args.coder_model,
        reviewer_agent=args.reviewer_agent,
        reviewer_cmd=args.reviewer_cmd,
        reviewer_model=args.reviewer_model,
        triage_agent=triage_agent,
        triage_cmd=triage_cmd,
        triage_model=triage_model,
        repro_cmd=args.repro_cmd,
        test_cmd=args.test_cmd,
        max_rounds=effective_max_rounds,
        timeout=args.timeout,
        cmd_timeout=args.cmd_timeout,
        state_dir=state_dir,
        worktree_dir=worktree_dir,
        branch_name=branch_name,
        skip_triage=args.skip_triage,
        skip_repro=args.skip_repro,
        allow_same_model=args.allow_same_model,
        allow_repro_edit=args.allow_repro_edit,
        keep_worktree=args.keep_worktree,
        cleanup_on_drop=args.cleanup_on_drop,
        verify_baseline=args.verify_baseline,
        confirmed_issue=args.confirmed_issue,
        issue_policy=effective_issue_policy,
    )
    return state, options, cfg


def _run_pipeline_cli(args: argparse.Namespace) -> int:
    state, options, cfg = _prepare_run(args)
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
        }
        print(json.dumps(payload, indent=2))
    else:
        print(format_run_result_human(result.state, state_dir=result.state_dir))
    return result.exit_code


def run_pipeline_command(args: argparse.Namespace) -> int:
    try:
        return _run_pipeline_cli(args)
    except (ConfigError, GitError, IntakeError, PipelineError, AgentError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
