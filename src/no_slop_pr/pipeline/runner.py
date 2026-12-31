"""Blueprint Bug-to-PR closed-loop state machine (Layer 1)."""

from __future__ import annotations

from dataclasses import dataclass
import os
import re
from typing import Any, Callable, Sequence

from no_slop_pr.agent_runner import (
    AgentExecResult,
    resolve_coding_agent,
    run_coding_agent,
    run_local_command,
    select_json_object,
)
from no_slop_pr.checks import classify_file, run_check
from no_slop_pr.config import Config, load_config
from no_slop_pr.git_ops import (
    commit_all_in_worktree,
    create_worktree,
    hash_files,
    list_worktree_changed_paths,
    remove_worktree,
    run_git,
)
from no_slop_pr.intake import wrap_untrusted_block
from no_slop_pr.models import AgentError, AttemptRecord, CheckResult, PipelineError, RunState, TaskBrief
from no_slop_pr.pipeline.guards import check_heterogeneity, check_repro_tamper, check_untrusted_sensitive_paths
from no_slop_pr.pipeline.state import LOGS_DIRNAME, atomic_write_text, save_state
from no_slop_pr.prompts import FIX_PROMPT, PR_DRAFT_TEMPLATE, REPRO_PROMPT

_PHASE_RANK: dict[str, int] = {
    "init": 0,
    "triaged": 1,
    "isolated": 2,
    "reproduced": 3,
    "fixing": 4,
    "verified": 5,
}
_CACHE_DIR_PARTS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
_CACHE_SUFFIXES = (".pyc", ".pyo")
_REPRO_REQUIRED_FIELDS = ("reproduced", "repro_command", "repro_files", "summary")


@dataclass(frozen=True)
class RunOptions:
    repo_root: str
    base_ref: str
    profile: str
    mode: str
    config_path: str | None
    no_config: bool
    coder_agent: str
    coder_cmd: str | None
    coder_model: str | None
    reviewer_agent: str
    reviewer_cmd: str | None
    reviewer_model: str | None
    triage_agent: str
    triage_cmd: str | None
    triage_model: str | None
    repro_cmd: str | None
    test_cmd: str | None
    max_rounds: int
    timeout: int
    cmd_timeout: int
    state_dir: str
    worktree_dir: str
    branch_name: str
    skip_triage: bool = False
    skip_repro: bool = False
    allow_same_model: bool = False
    allow_repro_edit: bool = False
    keep_worktree: bool = True
    cleanup_on_drop: bool = True
    verify_baseline: bool = False
    confirmed_issue: bool = False
    issue_policy: str | None = None


@dataclass(frozen=True)
class TriageStageResult:
    passed: bool
    verdict: str
    receipt_path: str
    summary: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class ReviewStageResult:
    passed: bool
    verdict: str
    receipt_path: str
    summary: str
    reviewer_model: str
    caller_reachability: str
    findings: list[dict[str, str]]
    verify_errors: list[str]
    payload: dict[str, Any]


TriageFn = Callable[[str, TaskBrief, Config, RunOptions, str], TriageStageResult]
ReviewFn = Callable[[str, str, str, TaskBrief, Config, RunOptions, str, int], ReviewStageResult]


@dataclass(frozen=True)
class StageRunners:
    triage_fn: TriageFn
    review_fn: ReviewFn


@dataclass(frozen=True)
class PipelineRunResult:
    state: RunState
    state_dir: str
    exit_code: int


def _filter_cache_paths(paths: Sequence[str]) -> list[str]:
    clean: list[str] = []
    for raw in paths:
        norm = raw.replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        if not norm:
            continue
        parts = set(norm.split("/"))
        if parts & _CACHE_DIR_PARTS or norm.endswith(_CACHE_SUFFIXES):
            continue
        clean.append(norm)
    return sorted(set(clean))


def _tail_exec(res: AgentExecResult, max_lines: int = 12, max_chars: int = 1200) -> str:
    combined_parts: list[str] = []
    if res.stdout.strip():
        combined_parts.append(res.stdout.strip())
    if res.stderr.strip():
        combined_parts.append(res.stderr.strip())
    text = "\n".join(combined_parts).strip()
    if not text:
        return "(no output)"
    lines = text.splitlines()[-max_lines:]
    return "\n".join(lines)[-max_chars:]


def _write_log(state_dir: str, name: str, *, header: str, res: AgentExecResult) -> str:
    log_path = os.path.join(state_dir, LOGS_DIRNAME, name)
    body = (
        f"# {header}\n"
        f"exit_code={res.exit_code} timed_out={res.timed_out} duration_s={res.duration_s}\n\n"
        f"--- STDOUT ---\n{res.stdout}\n\n"
        f"--- STDERR ---\n{res.stderr}\n"
    )
    return atomic_write_text(log_path, body)


def format_brief_for_prompt(
    brief: TaskBrief,
    *,
    include_contracts: bool = True,
    issue_policy: str = "require-endorsement",
    confirmed_issue: bool = False,
) -> str:
    """Format `TaskBrief` with trusted metadata/contracts strictly separated from untrusted issue content."""
    sections: list[str] = []
    contracts = brief.raw_metadata.get("repo_contracts")
    if include_contracts and isinstance(contracts, dict) and contracts:
        rendered = "\n\n".join(f"--- {rel} ---\n{text}" for rel, text in sorted(contracts.items()) if isinstance(text, str))
        if rendered:
            sections.append(f"=== TRUSTED REPOSITORY CONTRACTS ===\n{rendered}\n=== END TRUSTED CONTRACTS ===")

    if brief.source == "github_issue" or brief.issue_url:
        author_assoc = str(brief.raw_metadata.get("author_association") or "NONE")
        endorsed = brief.raw_metadata.get("maintainer_endorsed") is True
        comment_assocs = brief.raw_metadata.get("comment_author_associations") or []
        effective_confirmed = confirmed_issue or (
            issue_policy == "trust-issue" or (issue_policy == "require-endorsement" and endorsed)
        )
        meta_lines = [
            "=== TRUSTED ISSUE QUALITY METADATA (GitHub API / CLI) ===",
            f"issue_url: {brief.issue_url or '(none)'}",
            f"issue_policy: {issue_policy}",
            f"author_association: {author_assoc}",
            f"comment_author_associations: {', '.join(str(x) for x in comment_assocs) if comment_assocs else 'none'}",
            f"maintainer_endorsed: {'true' if endorsed else 'false'}",
            f"human_confirmed_issue: {'true' if confirmed_issue else 'false'}",
            (
                "endorsement_status: ENDORSED (lifts cold-path cap under active issue_policy)"
                if effective_confirmed
                else "endorsement_status: UNENDORSED external issue (apply full skepticism; public issues may be AI-scanned/synthetic — keep cold-path preconditions strictly enforced)"
            ),
            "=== END TRUSTED ISSUE QUALITY METADATA ===",
        ]
        sections.append("\n".join(meta_lines))

    task_lines = [f"Title: {brief.title}"]
    if brief.issue_url:
        task_lines.append(f"Issue URL: {brief.issue_url}")
    if brief.issue_author:
        task_lines.append(f"Issue Author: {brief.issue_author}")
    if brief.repro_hint:
        task_lines.append(f"Repro Hint: {brief.repro_hint}")
    if brief.constraints:
        task_lines.append("Constraints:\n" + "\n".join(f"- {c}" for c in brief.constraints))
    task_lines.append(f"\nDescription:\n{brief.body}")
    task_payload = "\n".join(task_lines)

    if brief.trust == "untrusted":
        sections.append(wrap_untrusted_block("untrusted_issue_data", task_payload))
    else:
        sections.append(f"=== TASK BRIEF (trusted) ===\n{task_payload}\n=== END TASK BRIEF ===")
    return "\n\n".join(sections)


def _build_repro_prompt(
    brief: TaskBrief,
    state: RunState,
    *,
    issue_policy: str = "require-endorsement",
    confirmed_issue: bool = False,
) -> str:
    return (
        f"{REPRO_PROMPT}\n"
        f"Repository base_ref: {state.base_ref} ({state.base_sha[:12]})\n"
        f"Source: {brief.source} | Trust: {brief.trust}\n\n"
        f"{format_brief_for_prompt(brief, issue_policy=issue_policy, confirmed_issue=confirmed_issue)}\n"
    )


def _build_fix_prompt(
    brief: TaskBrief,
    state: RunState,
    *,
    round_num: int,
    max_rounds: int,
    prev_reasons: list[str],
    effective_test_cmd: str | None,
    allow_repro_edit: bool,
    issue_policy: str = "require-endorsement",
    confirmed_issue: bool = False,
) -> str:
    locked_list = "\n".join(f"- {p}" for p in sorted(state.repro_files)) or "(none)"
    retry_block = ""
    if round_num > 1 and prev_reasons:
        retry_block = (
            "\n=== PREVIOUS ROUND BLOCKING REASONS (fix every item) ===\n"
            + "\n".join(f"- {r}" for r in prev_reasons)
            + "\n=== END PREVIOUS ROUND BLOCKING REASONS ===\n"
        )
    test_line = f"Regression test command: {effective_test_cmd}\n" if effective_test_cmd else ""
    edit_note = "editing locked repro files is explicitly allowed" if allow_repro_edit else "do NOT modify or delete locked repro files"
    repro_line = state.repro_command or "(skipped via --skip-repro)"
    return (
        f"{FIX_PROMPT}\n"
        f"Round: {round_num} of {max_rounds}\n"
        f"Base commit: {state.base_ref} ({state.base_sha[:12]})\n"
        f"Locked reproduction command: {repro_line}\n"
        f"Observed Red exit code: {state.repro_red_exit_code}\n"
        f"Observed Red output tail:\n{state.repro_red_output_tail or '(skipped)'}\n"
        f"Locked reproduction files ({edit_note}):\n{locked_list}\n"
        f"{test_line}"
        f"{retry_block}\n"
        f"{format_brief_for_prompt(brief, issue_policy=issue_policy, confirmed_issue=confirmed_issue)}\n"
    )


def _parse_repro_agent_json(stdout: str) -> dict[str, Any]:
    data = select_json_object(stdout, _REPRO_REQUIRED_FIELDS)
    if not isinstance(data["reproduced"], bool):
        raise AgentError("Repro agent field 'reproduced' must be a boolean")
    if not isinstance(data["repro_command"], str):
        raise AgentError("Repro agent field 'repro_command' must be a string")
    if not isinstance(data["repro_files"], list) or not all(isinstance(x, str) for x in data["repro_files"]):
        raise AgentError("Repro agent field 'repro_files' must be a list of strings")
    if not isinstance(data["summary"], str):
        raise AgentError("Repro agent field 'summary' must be a string")
    reason = data.get("reason_if_not", "")
    if not isinstance(reason, str):
        reason = str(reason)
    return {
        "reproduced": data["reproduced"],
        "repro_command": data["repro_command"].strip(),
        "repro_files": data["repro_files"],
        "summary": data["summary"].strip(),
        "reason_if_not": reason.strip(),
    }


def _extract_coder_summary(stdout: str, fallback_title: str) -> str:
    try:
        data = select_json_object(stdout, ("summary",))
        if isinstance(data.get("summary"), str) and data["summary"].strip():
            return data["summary"].strip()
    except AgentError:
        pass
    lines = [ln.strip() for ln in stdout.strip().splitlines() if ln.strip()]
    if lines:
        return " ".join(lines[-3:])[:400]
    return f"Minimal root-cause fix for: {fallback_title}"


def _sanitize_commit_subject(title: str) -> str:
    one_line = " ".join(title.replace("\r", " ").replace("\n", " ").split()).strip()
    one_line = re.sub(
        r"(?:Co-Authored-" r"By:|Generated\s+with|Written\s+by).*",
        "",
        one_line,
        flags=re.IGNORECASE,
    ).strip()
    if not one_line:
        one_line = "resolve reported issue"
    if not re.match(r"^(?:fix|feat|refactor|chore|bug)(?:\([^)]+\))?:", one_line, re.IGNORECASE):
        one_line = f"fix: {one_line}"
    return one_line[:72].rstrip()


def _git_diff_stat(worktree: str, base_sha: str) -> str:
    rc, out, _ = run_git(worktree, ["diff", "--stat", f"{base_sha}...HEAD"])
    return out.strip() if rc == 0 and out.strip() else "(diff stat unavailable)"


def render_pr_draft(
    state: RunState,
    *,
    coder_summary: str,
    diff_stat: str,
    check_result: CheckResult,
    review_result: ReviewStageResult,
    options: RunOptions,
    last_attempt: AttemptRecord,
) -> str:
    """Deterministically synthesize a ready-to-review PR draft Markdown document (zero LLM calls)."""
    issue_line = f"Fixes {state.brief.issue_url}\n\n" if state.brief.issue_url else ""
    effective_test_cmd = options.test_cmd or state.brief.test_cmd
    if effective_test_cmd and last_attempt.test_exit_code is not None:
        regression_line = f"- **Regression test command:** `{effective_test_cmd}` -> exit code `{last_attempt.test_exit_code}`\n"
    else:
        regression_line = ""
    m = check_result.metrics
    return PR_DRAFT_TEMPLATE.format(
        title=state.brief.title,
        issue_line=issue_line,
        coder_summary=coder_summary,
        diff_stat=diff_stat,
        repro_command=state.repro_command or "(skipped via --skip-repro)",
        repro_red_exit_code=state.repro_red_exit_code if state.repro_red_exit_code is not None else "n/a",
        repro_red_output_tail=state.repro_red_output_tail or "(no output)",
        repro_green_exit_code=last_attempt.repro_exit_code if last_attempt.repro_exit_code is not None else "n/a",
        regression_line=regression_line,
        profile=check_result.profile,
        check_verdict="PASS" if check_result.passed else "FAIL",
        prod_files=len(m.prod_files),
        prod_added=m.prod_added,
        prod_deleted=m.prod_deleted,
        prod_net=m.prod_net,
        test_files=len(m.test_files),
        test_added=m.test_added,
        test_deleted=m.test_deleted,
        test_net=m.test_net,
        doc_files=len(m.doc_files),
        review_verdict=review_result.verdict,
        author_model=options.coder_model or "unspecified",
        reviewer_model=review_result.reviewer_model,
        caller_reachability=review_result.caller_reachability,
        review_receipt_path=review_result.receipt_path,
        branch_name=state.branch_name or "(detached)",
        worktree_path=state.worktree_path or "(none)",
    )


def _write_escalation_summary(state: RunState, state_dir: str) -> str:
    lines = [
        f"# Escalation Summary: {state.brief.title}",
        "",
        f"- **Run ID:** `{state.run_id}`",
        f"- **Stop Reason:** `{state.stop_reason}`",
        f"- **Branch:** `{state.branch_name}`",
        f"- **Worktree:** `{state.worktree_path}`",
        f"- **Locked Repro Command:** `{state.repro_command}` (Red exit={state.repro_red_exit_code})",
        "",
        "## Attempts",
    ]
    for att in state.attempts:
        lines.append(
            f"- **Round {att.round_num}:** repro={att.repro_exit_code}, test={att.test_exit_code}, "
            f"check={att.check_verdict or '-'}, review={att.review_verdict or '-'}, head={att.head_sha or '-'}"
        )
        for reason in att.blocking_reasons:
            lines.append(f"  - {reason}")
    lines.extend(["", "The isolated worktree and branch were preserved for manual inspection."])
    return atomic_write_text(os.path.join(state_dir, "escalation-summary.md"), "\n".join(lines) + "\n")


def _fail_run(state: RunState, state_dir: str, reason: str) -> PipelineRunResult:
    state.phase = "failed"
    state.stop_reason = reason
    save_state(state_dir, state)
    return PipelineRunResult(state=state, state_dir=state_dir, exit_code=1)


def run_pipeline(
    state: RunState,
    options: RunOptions,
    runners: StageRunners,
) -> PipelineRunResult:
    """Execute the deterministic Blueprint Bug-to-PR pipeline from `state.phase`."""
    het_err = check_heterogeneity(
        options.coder_model,
        options.reviewer_model,
        allow_same_model=options.allow_same_model,
    )
    if het_err:
        raise PipelineError(het_err)

    state_dir = options.state_dir
    cfg = load_config(
        state.repo_root,
        base_ref=state.base_ref,
        config_path=options.config_path,
        profile_override=options.profile,
        no_config=options.no_config,
    )
    effective_test_cmd = options.test_cmd or state.brief.test_cmd
    effective_issue_policy = options.issue_policy or cfg.run.issue_policy
    protected_paths = cfg.run.protected_paths
    rank = _PHASE_RANK.get(state.phase)
    if rank is None:
        raise PipelineError(f"Cannot execute pipeline from phase {state.phase!r}")

    if rank == 0:
        save_state(state_dir, state)

    # Phase 1: Triage (read-only, independent of coder, before creating any worktree)
    if rank < 1:
        if options.skip_triage:
            state.phase = "triaged"
            save_state(state_dir, state)
        else:
            triage_res = runners.triage_fn(state.repo_root, state.brief, cfg, options, state_dir)
            state.triage_receipt_path = triage_res.receipt_path
            if not triage_res.passed:
                state.phase = "dropped"
                state.stop_reason = f"TRIAGE_{triage_res.verdict}: {triage_res.summary}"
                if state.worktree_path and options.cleanup_on_drop and os.path.isdir(state.worktree_path):
                    remove_worktree(state.repo_root, state.worktree_path, force=True)
                    state.worktree_path = None
                save_state(state_dir, state)
                return PipelineRunResult(state=state, state_dir=state_dir, exit_code=1)
            state.phase = "triaged"
            save_state(state_dir, state)

    # Phase 2: Isolate in an off-repo git worktree on a dedicated feature branch
    if rank < 2:
        create_worktree(state.repo_root, options.worktree_dir, options.branch_name, state.base_sha)
        state.worktree_path = os.path.realpath(options.worktree_dir)
        state.branch_name = options.branch_name
        if options.verify_baseline and effective_test_cmd:
            base_res = run_local_command(effective_test_cmd, state.worktree_path, options.cmd_timeout)
            _write_log(state_dir, "baseline-test.log", header=f"baseline: {effective_test_cmd}", res=base_res)
            if base_res.timed_out:
                return _fail_run(state, state_dir, f"BASELINE_TESTS_TIMED_OUT ({options.cmd_timeout}s)")
            if base_res.exit_code != 0:
                return _fail_run(state, state_dir, f"BASELINE_TESTS_FAILED (exit {base_res.exit_code})")
        state.phase = "isolated"
        save_state(state_dir, state)

    worktree = state.worktree_path
    if not worktree or not os.path.isdir(worktree):
        raise PipelineError(f"Worktree path is missing or invalid: {worktree!r}")

    # Phase 3: Repro-First (Fail-to-Pass Red verification on unmodified base)
    if rank < 3:
        explicit_repro = options.repro_cmd or state.brief.repro_cmd
        if options.skip_repro:
            state.repro_command = explicit_repro
            state.repro_files = {}
            state.repro_red_exit_code = None
            state.repro_red_output_tail = "(repro skipped via --skip-repro)"
            state.phase = "reproduced"
            save_state(state_dir, state)
        elif explicit_repro:
            cmd_res = run_local_command(explicit_repro, worktree, options.cmd_timeout)
            _write_log(state_dir, "repro-red.log", header=f"repro-red: {explicit_repro}", res=cmd_res)
            if cmd_res.timed_out:
                return _fail_run(state, state_dir, f"REPRO_CMD_TIMED_OUT ({options.cmd_timeout}s)")
            if cmd_res.exit_code == 0:
                return _fail_run(state, state_dir, "REPRO_DID_NOT_FAIL")
            state.repro_command = explicit_repro
            state.repro_files = {}
            state.repro_red_exit_code = cmd_res.exit_code
            state.repro_red_output_tail = _tail_exec(cmd_res)
            state.phase = "reproduced"
            save_state(state_dir, state)
        else:
            coder_adapter, coder_argv = resolve_coding_agent(
                options.coder_agent,
                options.coder_cmd,
                options.coder_model,
                avoid_model=options.reviewer_model,
            )
            repro_prompt = _build_repro_prompt(
                state.brief,
                state,
                issue_policy=effective_issue_policy,
                confirmed_issue=options.confirmed_issue,
            )
            agent_res = run_coding_agent(coder_adapter, coder_argv, repro_prompt, worktree, options.timeout)
            _write_log(state_dir, "repro-agent.log", header=f"repro-agent ({coder_adapter})", res=agent_res)
            if agent_res.timed_out:
                return _fail_run(state, state_dir, f"REPRO_AGENT_TIMED_OUT ({options.timeout}s)")
            if agent_res.exit_code != 0:
                return _fail_run(state, state_dir, f"REPRO_AGENT_FAILED (exit {agent_res.exit_code})")
            try:
                repro_data = _parse_repro_agent_json(agent_res.stdout)
            except AgentError as exc:
                return _fail_run(state, state_dir, f"REPRO_OUTPUT_INVALID: {exc}")
            if not repro_data["reproduced"]:
                detail = repro_data["reason_if_not"] or repro_data["summary"] or "agent reported reproduced=false"
                return _fail_run(state, state_dir, f"REPRO_NOT_REPRODUCED: {detail}")
            repro_cmd = repro_data["repro_command"]
            if not repro_cmd:
                return _fail_run(state, state_dir, "REPRO_COMMAND_EMPTY")

            changed_repro = _filter_cache_paths(list_worktree_changed_paths(worktree, state.base_sha))
            bad_repro_paths = check_untrusted_sensitive_paths(
                changed_repro,
                trust=state.brief.trust,
                protected_paths=protected_paths,
            )
            if bad_repro_paths:
                return _fail_run(state, state_dir, f"UNTRUSTED_SENSITIVE_PATH_MODIFIED: {', '.join(bad_repro_paths)}")

            cmd_res = run_local_command(repro_cmd, worktree, options.cmd_timeout)
            _write_log(state_dir, "repro-red.log", header=f"repro-red: {repro_cmd}", res=cmd_res)
            if cmd_res.timed_out:
                return _fail_run(state, state_dir, f"REPRO_CMD_TIMED_OUT ({options.cmd_timeout}s)")
            if cmd_res.exit_code == 0:
                return _fail_run(state, state_dir, "REPRO_DID_NOT_FAIL")

            declared = _filter_cache_paths(repro_data["repro_files"])
            post_changed = _filter_cache_paths(list_worktree_changed_paths(worktree, state.base_sha))
            to_lock = sorted(set(declared) | set(post_changed))
            state.repro_command = repro_cmd
            state.repro_files = hash_files(worktree, to_lock) if to_lock else {}
            state.repro_red_exit_code = cmd_res.exit_code
            state.repro_red_output_tail = _tail_exec(cmd_res)
            state.phase = "reproduced"
            save_state(state_dir, state)

    if not state.repro_command and not options.skip_repro:
        raise PipelineError("Cannot enter Fix loop without a locked repro_command")

    # Phase 4: Bounded Fix -> Guards -> Repro Green -> Test -> Check -> Cross-Model Review Loop
    coder_adapter, coder_argv = resolve_coding_agent(
        options.coder_agent,
        options.coder_cmd,
        options.coder_model,
        avoid_model=options.reviewer_model,
    )
    start_round = len(state.attempts) + 1
    if start_round > options.max_rounds:
        state.phase = "escalated"
        state.stop_reason = "MAX_ROUNDS_EXCEEDED"
        _write_escalation_summary(state, state_dir)
        save_state(state_dir, state)
        return PipelineRunResult(state=state, state_dir=state_dir, exit_code=1)

    for round_num in range(start_round, options.max_rounds + 1):
        state.phase = "fixing"
        save_state(state_dir, state)

        prev_reasons = list(state.attempts[-1].blocking_reasons) if state.attempts else []
        fix_prompt = _build_fix_prompt(
            state.brief,
            state,
            round_num=round_num,
            max_rounds=options.max_rounds,
            prev_reasons=prev_reasons,
            effective_test_cmd=effective_test_cmd,
            allow_repro_edit=options.allow_repro_edit,
            issue_policy=effective_issue_policy,
            confirmed_issue=options.confirmed_issue,
        )
        fix_res = run_coding_agent(coder_adapter, coder_argv, fix_prompt, worktree, options.timeout)
        _write_log(state_dir, f"fix-round-{round_num}.log", header=f"fix round {round_num} ({coder_adapter})", res=fix_res)

        attempt = AttemptRecord(round_num=round_num)
        blocking: list[str] = []
        coder_summary = _extract_coder_summary(fix_res.stdout, state.brief.title)

        if fix_res.timed_out:
            blocking.append(f"FIX_AGENT_TIMED_OUT: coding agent timed out after {options.timeout}s")
        elif fix_res.exit_code != 0:
            blocking.append(f"FIX_AGENT_FAILED: coding agent exited {fix_res.exit_code}: {_tail_exec(fix_res)}")

        # 4b. Deterministic Untrusted-Path, Repro-Tamper, and Non-Empty Diff Guards
        if not blocking:
            changed_paths = _filter_cache_paths(list_worktree_changed_paths(worktree, state.base_sha))
            bad_paths = check_untrusted_sensitive_paths(
                changed_paths,
                trust=state.brief.trust,
                protected_paths=protected_paths,
            )
            if bad_paths:
                blocking.append(f"UNTRUSTED_SENSITIVE_PATH_MODIFIED: {', '.join(bad_paths)}")
            tampered = check_repro_tamper(worktree, state.repro_files, allow_repro_edit=options.allow_repro_edit)
            if tampered:
                blocking.append(f"REPRO_TEST_MODIFIED_DURING_FIX: {'; '.join(tampered)}")
            non_repro = [p for p in changed_paths if p not in state.repro_files]
            if not non_repro:
                blocking.append("NO_PRODUCTION_DIFF: fix produced no changes outside locked reproduction files")
            elif cfg.budget.require_prod_files and not any(classify_file(p) == "prod" for p in non_repro):
                blocking.append("ZERO_PROD_FILES: fix did not modify any production file")

        # 4c. Deterministic Repro Green Check
        if not blocking and state.repro_command:
            green_res = run_local_command(state.repro_command, worktree, options.cmd_timeout)
            _write_log(state_dir, f"repro-green-round-{round_num}.log", header=f"repro-green round {round_num}", res=green_res)
            attempt.repro_exit_code = -1 if green_res.timed_out else green_res.exit_code
            if green_res.timed_out:
                blocking.append(f"REPRO_GREEN_TIMED_OUT: repro command timed out after {options.cmd_timeout}s")
            elif green_res.exit_code != 0:
                blocking.append(f"REPRO_STILL_FAILING (exit {green_res.exit_code}): {_tail_exec(green_res)}")

        # 4d. Deterministic Regression Test Check
        if not blocking and effective_test_cmd:
            test_res = run_local_command(effective_test_cmd, worktree, options.cmd_timeout)
            _write_log(state_dir, f"test-round-{round_num}.log", header=f"test round {round_num}", res=test_res)
            attempt.test_exit_code = -1 if test_res.timed_out else test_res.exit_code
            if test_res.timed_out:
                blocking.append(f"TEST_CMD_TIMED_OUT: test command timed out after {options.cmd_timeout}s")
            elif test_res.exit_code != 0:
                blocking.append(f"TEST_CMD_FAILED (exit {test_res.exit_code}): {_tail_exec(test_res)}")

        # 4e. Clean Round Commit + Deterministic Mechanical Gate (`no-slop-pr check`)
        check_res: CheckResult | None = None
        if not blocking:
            commit_msg = _sanitize_commit_subject(state.brief.title)
            attempt.head_sha = commit_all_in_worktree(worktree, commit_msg, base_sha=state.base_sha)
            check_res = run_check(
                worktree,
                cfg,
                base_ref=state.base_sha,
                head_ref="HEAD",
                explicit_config=bool(options.config_path),
            )
            attempt.check_verdict = "PASS" if check_res.passed else "FAIL"
            if not check_res.passed:
                for f in check_res.errors:
                    loc = f"{f.file}:{f.line}: " if f.file and f.line is not None else (f"{f.file}: " if f.file else "")
                    blocking.append(f"CHECK_FAILED [{f.code}] {loc}{f.message}")

        # 4f. Cross-Model Blind Review (`no-slop-pr review` + `verify`)
        review_res: ReviewStageResult | None = None
        if not blocking:
            review_res = runners.review_fn(worktree, state.base_sha, "HEAD", state.brief, cfg, options, state_dir, round_num)
            attempt.review_verdict = review_res.verdict
            state.review_receipt_path = review_res.receipt_path
            if not review_res.passed:
                for item in review_res.findings:
                    blocking.append(f"REVIEW_FINDING [{item['file']}]: {item['reason']} -> {item['fix']}")
                for verr in review_res.verify_errors:
                    blocking.append(f"VERIFY_FAILED: {verr}")
                if not blocking:
                    blocking.append(f"REVIEW_{review_res.verdict}: {review_res.summary or 'review did not pass'}")

        attempt.blocking_reasons = blocking
        state.attempts.append(attempt)

        if not blocking and check_res is not None and review_res is not None:
            state.phase = "verified"
            save_state(state_dir, state)
            draft_md = render_pr_draft(
                state,
                coder_summary=coder_summary,
                diff_stat=_git_diff_stat(worktree, state.base_sha),
                check_result=check_res,
                review_result=review_res,
                options=options,
                last_attempt=attempt,
            )
            draft_path = atomic_write_text(os.path.join(state_dir, "pr-draft.md"), draft_md)
            state.pr_draft_path = draft_path
            state.phase = "completed"
            state.stop_reason = None
            save_state(state_dir, state)
            if not options.keep_worktree:
                remove_worktree(state.repo_root, worktree, force=True)
                state.worktree_path = None
                save_state(state_dir, state)
            return PipelineRunResult(state=state, state_dir=state_dir, exit_code=0)

        save_state(state_dir, state)
        if round_num == options.max_rounds:
            state.phase = "escalated"
            state.stop_reason = "MAX_ROUNDS_EXCEEDED"
            _write_escalation_summary(state, state_dir)
            save_state(state_dir, state)
            return PipelineRunResult(state=state, state_dir=state_dir, exit_code=1)

    raise PipelineError("Unexpected termination of bounded fix loop")
