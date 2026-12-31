"""CLI handler for `no-slop-pr run` Blueprint Bug-to-PR pipeline (Layer 2)."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from typing import Any

from no_slop_pr.config import ConfigError
from no_slop_pr.formatting import format_run_plan_human
from no_slop_pr.git_ops import GitError, detect_base_ref, get_repo_root, resolve_commit_sha
from no_slop_pr.intake import fetch_github_issue, load_brief_file
from no_slop_pr.models import AgentError, IntakeError, PipelineError, RunState
from no_slop_pr.pipeline import (
    check_heterogeneity,
    default_branch_name,
    default_state_dir,
    generate_run_id,
    load_state,
    validate_off_repo_dir,
    validate_resumable_state,
)

MAX_ALLOWED_ROUNDS = 3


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


def _planned_phases(start_phase: str, *, skip_triage: bool, has_repro_cmd: bool, has_test_cmd: bool, max_rounds: int) -> list[str]:
    phases: list[str] = []
    order = {"init": 0, "triaged": 1, "isolated": 2, "reproduced": 3, "fixing": 4, "verified": 5}
    rank = order.get(start_phase, 0)
    if rank <= 0:
        phases.append("1. triage (skipped via --skip-triage)" if skip_triage else "1. triage (independent read-only kill-switch)")
    if rank <= 1:
        phases.append("2. isolate (create off-repo git worktree on feature branch)")
    if rank <= 2:
        phases.append(
            "3. repro-first (run explicit --repro-cmd and verify Red)"
            if has_repro_cmd
            else "3. repro-first (fresh Repro session + deterministic Red verification)"
        )
    if rank <= 4:
        test_note = " -> test-cmd" if has_test_cmd else ""
        phases.append(f"4. bounded fix loop (max {max_rounds} round(s): fresh Fix -> guards -> repro Green{test_note} -> check -> cross-model review)")
    phases.append("5. synthesize pr-draft.md (stop locally before git push)")
    return phases


def build_dry_run_plan(
    state: RunState,
    *,
    state_dir: str,
    worktree_dir: str,
    branch_name: str,
    args: argparse.Namespace,
    triage_agent: str,
    triage_model: str | None,
) -> dict[str, Any]:
    effective_repro = args.repro_cmd or state.repro_command or state.brief.repro_cmd
    effective_test = args.test_cmd or state.brief.test_cmd
    return {
        "dry_run": True,
        "run_id": state.run_id,
        "phase": state.phase,
        "source": state.brief.source,
        "trust": state.brief.trust,
        "title": state.brief.title,
        "issue_url": state.brief.issue_url,
        "issue_author": state.brief.issue_author,
        "repo_root": state.repo_root,
        "base_ref": state.base_ref,
        "base_sha": state.base_sha,
        "state_dir": state_dir,
        "worktree_dir": worktree_dir,
        "branch_name": branch_name,
        "profile": args.profile,
        "mode": args.mode,
        "coder_agent": args.coder_agent,
        "coder_model": args.coder_model,
        "reviewer_agent": args.reviewer_agent,
        "reviewer_model": args.reviewer_model,
        "triage_agent": triage_agent,
        "triage_model": triage_model,
        "repro_cmd": effective_repro,
        "test_cmd": effective_test,
        "max_rounds": args.max_rounds,
        "timeout": args.timeout,
        "cmd_timeout": args.cmd_timeout,
        "skip_triage": args.skip_triage,
        "sanitization_notes": list(state.brief.raw_metadata.get("sanitization_notes", [])),
        "phases": _planned_phases(
            state.phase,
            skip_triage=args.skip_triage,
            has_repro_cmd=bool(effective_repro),
            has_test_cmd=bool(effective_test),
            max_rounds=args.max_rounds,
        ),
    }


def _prepare_run(args: argparse.Namespace) -> tuple[RunState, str, str, str, str, str | None, str | None]:
    if args.max_rounds < 1 or args.max_rounds > MAX_ALLOWED_ROUNDS:
        raise PipelineError(f"--max-rounds must be between 1 and {MAX_ALLOWED_ROUNDS}, got {args.max_rounds}")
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
        validate_resumable_state(state, expected_repo_root=expected_repo)
        validate_off_repo_dir(state.repo_root, state_dir, "--state-dir")
        worktree_dir = state.worktree_path or (
            validate_off_repo_dir(state.repo_root, args.worktree_dir, "--worktree-dir")
            if args.worktree_dir
            else os.path.join(state_dir, "worktree")
        )
        branch_name = state.branch_name or args.branch or default_branch_name(state.brief.title, state.run_id)
        return state, state_dir, worktree_dir, branch_name, triage_agent, triage_cmd, triage_model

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
    return state, state_dir, worktree_dir, branch_name, triage_agent, triage_cmd, triage_model


def _run_pipeline_cli(args: argparse.Namespace) -> int:
    state, state_dir, worktree_dir, branch_name, triage_agent, _triage_cmd, triage_model = _prepare_run(args)
    if args.dry_run:
        plan = build_dry_run_plan(
            state,
            state_dir=state_dir,
            worktree_dir=worktree_dir,
            branch_name=branch_name,
            args=args,
            triage_agent=triage_agent,
            triage_model=triage_model,
        )
        print(json.dumps(plan, indent=2) if args.json else format_run_plan_human(plan))
        return 0
    raise PipelineError("Blueprint execution loop is not enabled yet; pass --dry-run to inspect the validated plan")


def run_pipeline_command(args: argparse.Namespace) -> int:
    try:
        return _run_pipeline_cli(args)
    except (ConfigError, GitError, IntakeError, PipelineError, AgentError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
