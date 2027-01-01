"""Blueprint Bug-to-PR closed-loop state machine (Layer 1)."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
import re
import shlex
from typing import Any, Callable, Sequence

from no_slop_pr.agent_runner import (
    AgentExecResult,
    resolve_coding_agent,
    run_coding_agent,
    run_local_command,
    select_json_object,
)
from no_slop_pr.checks import classify_file, is_ignored, run_check
from no_slop_pr.checks.engine import redact_sensitive_text
from no_slop_pr.config import VALID_REVIEW_LANES, VALID_TIERS, AiPolicyConfig, Config, ConfigError, apply_tier_budget, load_config
from no_slop_pr.git_ops import (
    GitError,
    commit_all_in_worktree,
    create_worktree,
    file_exists_at_ref,
    get_numstat,
    get_repo_root,
    get_symbolic_head,
    hash_files,
    list_committed_changed_paths,
    list_worktree_changed_paths,
    remove_worktree,
    resolve_commit_sha,
    run_git,
)
from no_slop_pr.intake import wrap_untrusted_block
from no_slop_pr.models import TERMINAL_RUN_PHASES, AgentError, AttemptRecord, CheckResult, PipelineError, RunState, StageUsage, TaskBrief
from no_slop_pr.pipeline.guards import (
    build_controversy_banner,
    check_heterogeneity,
    check_repro_tamper,
    check_untrusted_sensitive_paths,
    extract_repro_file_candidates,
    inspect_repro_command,
    is_issue_endorsed,
    normalize_repo_rel_path,
    quote_verbatim,
    resolve_review_lane,
    text_items,
    verify_angle_b_receipt,
)
from no_slop_pr.pipeline.handoff import StageHandoff, compose_cache_stable_prompt, save_handoff
from no_slop_pr.pipeline.hydrate import DEFAULT_HYDRATE_MAX_BYTES, HydrationResult, hydrate_context
from no_slop_pr.pipeline.state import (
    HYDRATED_CONTEXT_FILENAME,
    LOGS_DIRNAME,
    atomic_write_text,
    effective_resume_phase,
    is_budget_exceeded_stop,
    sanitize_json_value,
    sanitize_utf8_text,
    save_state,
)
from no_slop_pr.pipeline.usage import UsageLedger, parse_usage_from_output, render_usage_table_markdown
from no_slop_pr.prompts import FIX_PROMPT, PR_DRAFT_TEMPLATE, PR_FACTS_TEMPLATE, REPRO_PROMPT
from no_slop_pr.verify import is_placeholder_model, verify_receipt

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
    repro_files: tuple[str, ...] = ()
    setup_cmd: str | None = None
    hydrate_max_bytes: int = DEFAULT_HYDRATE_MAX_BYTES
    max_tokens: int | None = None
    max_cost_usd: float | None = None
    hydrated_context: str = ""
    handoff_json: str = ""
    review_lane: str = "auto"
    angle_b_agent: str | None = None
    angle_b_cmd: str | None = None
    angle_b_model: str | None = None
    coder_retry_agent: str | None = None
    coder_retry_cmd: str | None = None
    coder_retry_model: str | None = None


@dataclass(frozen=True)
class TriageStageResult:
    passed: bool
    verdict: str
    receipt_path: str
    summary: str
    payload: dict[str, Any]
    usage: StageUsage | None = None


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
    usage: StageUsage | None = None


@dataclass(frozen=True)
class AngleBStageResult:
    passed: bool
    dropped: bool
    verdict: str
    score_total: int
    min_score: int
    receipt_path: str
    summary: str
    reviewer_model: str
    vetoes: list[str]
    blocking_issues: list[str]
    subtraction_suggestions: list[str]
    verify_errors: list[str]
    payload: dict[str, Any]
    usage: StageUsage | None = None
    effective_max: int = 100
    nits: tuple[str, ...] = ()
    scores: dict[str, int | None] | None = None


TriageFn = Callable[[str, TaskBrief, Config, RunOptions, str], TriageStageResult]
ReviewFn = Callable[[str, str, str, TaskBrief, Config, RunOptions, str, int], ReviewStageResult]
AngleBFn = Callable[[str, str, str, TaskBrief, Config, RunOptions, str, int, str, str], AngleBStageResult]


@dataclass(frozen=True)
class StageRunners:
    triage_fn: TriageFn
    review_fn: ReviewFn
    angle_b_fn: AngleBFn | None = None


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


def _list_dirty_non_cache_entries(worktree: str) -> list[str]:
    """Return dirty `git status --porcelain -z -uall` entries, ignoring only untracked cache-only paths."""
    rc_st, status_out, status_err = run_git(worktree, ["status", "--porcelain", "-z", "-uall"])
    if rc_st != 0:
        raise PipelineError(f"git status failed: {status_err.strip()}")
    if not status_out:
        return []
    tokens = status_out.split("\x00")
    dirty: list[str] = []
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry:
            continue
        xy = entry[:2]
        path = entry[3:] if len(entry) >= 4 else ""
        if xy == "??":
            if _filter_cache_paths([path]):
                dirty.append(entry)
        else:
            dirty.append(entry)
            if xy[0] in ("R", "C") and idx < len(tokens):
                idx += 1
    return dirty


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
    return atomic_write_text(log_path, sanitize_utf8_text(body))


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
    handoff_json: str = "",
    hydrated_context: str = "",
) -> str:
    sections = [
        f"Repository base_ref: {state.base_ref} ({state.base_sha[:12]})\n"
        f"Source: {brief.source} | Trust: {brief.trust}",
        format_brief_for_prompt(brief, issue_policy=issue_policy, confirmed_issue=confirmed_issue),
    ]
    if handoff_json.strip():
        sections.append(
            f"=== STAGE HANDOFF (JSON) ===\n{handoff_json.strip()}\n=== END STAGE HANDOFF ==="
        )
    if hydrated_context.strip():
        sections.append(
            f"=== PRE-HYDRATED REPOSITORY CONTEXT (deterministic, zero-LLM) ===\n"
            f"{hydrated_context.strip()}\n"
            f"=== END PRE-HYDRATED REPOSITORY CONTEXT ==="
        )
    return compose_cache_stable_prompt(REPRO_PROMPT, "\n\n".join(sections) + "\n")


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
    handoff_json: str = "",
    hydrated_context: str = "",
) -> str:
    locked_list = "\n".join(f"- {p}" for p in sorted(state.repro_files)) or "(none)"
    test_line = f"Regression test command: {effective_test_cmd}\n" if effective_test_cmd else ""
    if allow_repro_edit:
        edit_note = "editing locked repro files is explicitly allowed"
        locked_extra = ""
    else:
        edit_note = "do NOT modify or delete locked repro files"
        locked_extra = (
            "If a reviewer requests extra tests while an owning test file is locked above, "
            "add them in a separate focused test file instead of modifying any locked file.\n"
            if state.repro_files
            else ""
        )
    repro_line = state.repro_command or "(skipped via --skip-repro)"

    # Place run-invariant context before round-varying tail so prefix caches reuse across rounds.
    invariant_header = (
        f"Base commit: {state.base_ref} ({state.base_sha[:12]})\n"
        f"Locked reproduction command: {repro_line}\n"
        f"Observed Red exit code: {state.repro_red_exit_code}\n"
        f"Observed Red output tail:\n{state.repro_red_output_tail or '(skipped)'}\n"
        f"Locked reproduction files ({edit_note}):\n{locked_list}\n"
        f"{locked_extra}"
        f"{test_line}"
    ).rstrip()
    sections = [
        invariant_header,
        format_brief_for_prompt(brief, issue_policy=issue_policy, confirmed_issue=confirmed_issue),
    ]
    if hydrated_context.strip():
        sections.append(
            f"=== PRE-HYDRATED REPOSITORY CONTEXT (deterministic, zero-LLM) ===\n"
            f"{hydrated_context.strip()}\n"
            f"=== END PRE-HYDRATED REPOSITORY CONTEXT ==="
        )
    if handoff_json.strip():
        sections.append(
            f"=== STAGE HANDOFF (JSON) ===\n{handoff_json.strip()}\n=== END STAGE HANDOFF ==="
        )
    round_lines = [f"Round: {round_num} of {max_rounds}"]
    if round_num > 1 and prev_reasons:
        round_lines.append(
            "=== PREVIOUS ROUND BLOCKING REASONS (fix every item) ===\n"
            + "\n".join(f"- {r}" for r in prev_reasons)
            + "\n=== END PREVIOUS ROUND BLOCKING REASONS ==="
        )
    sections.append("\n".join(round_lines))
    return compose_cache_stable_prompt(FIX_PROMPT, "\n\n".join(sections) + "\n")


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
            return sanitize_utf8_text(data["summary"].strip())
    except AgentError:
        pass
    lines = [ln.strip() for ln in stdout.strip().splitlines() if ln.strip()]
    if lines:
        return sanitize_utf8_text(" ".join(lines[-3:])[:400])
    return sanitize_utf8_text(f"Minimal root-cause fix for: {fallback_title}")


_COMMIT_AI_ATTR_RE = re.compile(
    r"(?:Co-Authored-" r"By\s*:?.*(?:"
    r"claude|gemini|anthropic|openai|chatgpt|gpt|copilot|cursor|windsurf|codex|antigravity|"
    r"devin|aider|cline|roo[\s_-]?code|openhands|swe[\s_-]?agent|qwen|deepseek|noreply@anthropic\.com"
    r").*|"
    r"(?:Generated|Created|Written|Authored)\s+(?:with|by)\s+"
    r"(?:Claude|Codex|Gemini|Copilot|GPT|Cursor|Aider|ChatGPT|Anthropic|OpenAI|Windsurf|"
    r"Antigravity|Devin|Cline|Roo[\s_-]?Code|OpenHands|SWE[\s_-]?agent|Qwen|DeepSeek|AI)\b.*)",
    re.IGNORECASE,
)
_COMMIT_LOCAL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])/(?:Users|home)/[A-Za-z0-9._-]+/\S*|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+\\\S*",
    re.IGNORECASE,
)


def _strip_local_path_match(m: re.Match[str]) -> str:
    raw = m.group(0).rstrip(".,;:!?)\"'")
    base = os.path.basename(raw.replace("\\", "/").rstrip("/"))
    return base if base and "." in base else ""


_DANGLING_TAIL_WORDS = frozenset(
    "and or but nor the a an to of in on at by for with from as into via "
    "when while that which if is are was were be".split()
)


def _sanitize_commit_subject(title: str) -> str:
    one_line = " ".join(title.replace("\r", " ").replace("\n", " ").split()).strip()
    one_line = _COMMIT_LOCAL_PATH_RE.sub(_strip_local_path_match, one_line)
    one_line = _COMMIT_AI_ATTR_RE.sub("", one_line)
    one_line = " ".join(one_line.split()).strip(" -:")
    if not one_line or re.fullmatch(r"(?:fix|feat|refactor|chore|bug)(?:\([^)]+\))?:?", one_line, re.IGNORECASE):
        one_line = "resolve reported issue"
    if not re.match(r"^(?:fix|feat|refactor|chore|bug)(?:\([^)]+\))?:", one_line, re.IGNORECASE):
        one_line = f"fix: {one_line}"
    if len(one_line) <= 72:
        return one_line
    cut = one_line[:72]
    if one_line[72] != " ":
        last_space = cut.rfind(" ")
        if last_space > 20:
            cut = cut[:last_space]
    cut = cut.rstrip(" ,;:-")
    while True:
        head, sep, last = cut.rpartition(" ")
        is_first_word = head.endswith(":") and " " not in head
        if not sep or is_first_word or last.lower() not in _DANGLING_TAIL_WORDS:
            return cut
        cut = head.rstrip(" ,;:-")


def _sanitize_public(value: Any, worktree_path: str | None) -> Any:
    """Relativize worktree paths, then redact local home paths and secrets recursively."""
    if isinstance(value, str):
        if worktree_path:
            value = _relativize_worktree_paths(value, worktree_path)
        return redact_sensitive_text(value)
    if isinstance(value, dict):
        return {_sanitize_public(k, worktree_path): _sanitize_public(v, worktree_path) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_public(v, worktree_path) for v in value]
    return value


def _relativize_worktree_paths(text: str, worktree_path: str | None) -> str:
    if not text or not worktree_path:
        return text
    out = text
    candidates = dict.fromkeys(
        p for p in (os.path.realpath(worktree_path), os.path.abspath(worktree_path), worktree_path) if p
    )
    for prefix in sorted(candidates, key=len, reverse=True):
        norm = prefix.rstrip("/\\")
        if not norm:
            continue
        out = out.replace(norm + os.sep, "")
        out = out.replace(norm + "/", "")
        out = out.replace(norm + "\\", "")
        out = out.replace(norm, ".")
    return out


def _compose_overall_coder_summary(attempts: Sequence[AttemptRecord], fallback_title: str) -> str:
    summaries: list[tuple[int, str]] = []
    for att in attempts:
        if att.coder_summary and att.coder_summary.strip():
            text = att.coder_summary.strip()
            if not summaries or summaries[-1][1] != text:
                summaries.append((att.round_num, text))
    if not summaries:
        return f"Minimal root-cause fix for: {fallback_title}"
    if len(summaries) == 1:
        return summaries[0][1]
    _, first_text = summaries[0]
    last_round, last_text = summaries[-1]
    if first_text.lower() in last_text.lower():
        return last_text
    return f"{first_text}\n\nFollow-up refinement (Round {last_round}): {last_text}"


def _git_diff_stat(worktree: str, base_sha: str) -> str:
    rc, out, _ = run_git(worktree, ["diff", "--stat", f"{base_sha}...HEAD"])
    return out.strip("\r\n") if rc == 0 and out.strip() else "(diff stat unavailable)"


def _verify_expected_branch(worktree: str, expected_branch: str | None) -> str | None:
    if not expected_branch:
        return None
    sym = get_symbolic_head(worktree)
    expected_ref = f"refs/heads/{expected_branch}"
    if sym != expected_ref:
        return f"WORKTREE_BRANCH_CHANGED: expected HEAD attached to {expected_ref!r}, found {sym or 'detached HEAD'!r}"
    return None


def _check_repro_prod_modifications(worktree: str, base_sha: str, changed_paths: Sequence[str]) -> list[str]:
    touched_prod: list[str] = []
    for rel in _filter_cache_paths(changed_paths):
        if classify_file(rel) != "test" and file_exists_at_ref(worktree, base_sha, rel):
            touched_prod.append(rel)
    return sorted(set(touched_prod))


def _resolve_run_tier(state: RunState) -> str | None:
    opt_tier = state.run_options.get("complexity_tier")
    if isinstance(opt_tier, str) and opt_tier in VALID_TIERS:
        return opt_tier
    triage_path = (state.triage_receipt_path or "").strip()
    if triage_path and os.path.isfile(triage_path):
        try:
            with open(triage_path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            triage_obj = raw.get("triage") if isinstance(raw, dict) else None
            tier = triage_obj.get("complexity_tier") if isinstance(triage_obj, dict) else None
            if isinstance(tier, str) and tier in VALID_TIERS:
                return tier
        except (OSError, ValueError):
            pass
    return None


def _diff_prod_counts(worktree: str, base_sha: str, cfg: Config) -> tuple[int, int]:
    """Return `(prod_net, prod_added)` for `base_sha...HEAD` respecting `ignore_paths`."""
    prod_added = 0
    prod_deleted = 0
    for st in get_numstat(worktree, base_sha, "HEAD"):
        if is_ignored(st.path, cfg.checks.ignore_paths) or st.is_pure_rename or st.is_binary:
            continue
        if classify_file(st.path) == "prod":
            prod_added += st.added or 0
            prod_deleted += st.deleted or 0
    return (prod_added - prod_deleted), prod_added


def _effective_check_config(
    cfg: Config,
    state: RunState,
    *,
    worktree: str | None = None,
    review_lane: str | None = None,
) -> Config:
    tier = _resolve_run_tier(state)
    if review_lane != "fast" and worktree is not None:
        prod_net, prod_added = _diff_prod_counts(worktree, state.base_sha, cfg)
        if prod_net > 35 or prod_added > 65:
            tier = "L2"
    return apply_tier_budget(cfg, tier)


def _can_reuse_existing_worktree(state: RunState) -> bool:
    if not state.worktree_path or not state.branch_name or not os.path.isdir(state.worktree_path):
        return False
    try:
        wt_root = get_repo_root(state.worktree_path)
        sym = get_symbolic_head(state.worktree_path)
    except GitError:
        return False
    return wt_root == os.path.realpath(state.worktree_path) and sym == f"refs/heads/{state.branch_name}"


def _load_verified_review_stage(
    state: RunState,
    options: RunOptions,
    *,
    worktree: str,
    cfg: Config,
    live_head: str,
    effective_issue_policy: str,
) -> ReviewStageResult:
    receipt_path = (state.review_receipt_path or "").strip()
    if not receipt_path or not os.path.isfile(receipt_path):
        raise PipelineError(f"Cannot resume verified checkpoint: review receipt not found ({receipt_path or 'missing'})")
    try:
        with open(receipt_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        raise PipelineError(f"Cannot resume verified checkpoint: failed to read review receipt {receipt_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise PipelineError(f"Cannot resume verified checkpoint: review receipt {receipt_path} must be a JSON object")

    endorsed = is_issue_endorsed(
        state.brief,
        issue_policy=effective_issue_policy,
        confirmed_issue=options.confirmed_issue,
    )
    verify_cfg = (
        replace(cfg, verify=replace(cfg.verify, require_distinct_reviewer_model=False))
        if options.allow_same_model
        else cfg
    )
    vres = verify_receipt(
        worktree,
        receipt_path,
        verify_cfg,
        base_ref=state.base_sha,
        head_ref="HEAD",
        skip_check=True,
        explicit_config=bool(options.config_path),
        issue_endorsed=endorsed,
    )
    if not vres.passed:
        err_summary = "; ".join(f"[{f.code}] {f.message}" for f in vres.errors[:5])
        raise PipelineError(f"Cannot resume verified checkpoint: review receipt verification failed ({err_summary})")

    verdict = raw.get("verdict")
    rec_head = raw.get("head_sha")
    if verdict != "SHIP" or not isinstance(rec_head, str) or rec_head.strip().lower() != live_head.lower():
        raise PipelineError(
            f"Cannot resume verified checkpoint: receipt verdict/head_sha invalid (verdict={verdict!r}, head={rec_head!r})"
        )
    rec_base = raw.get("base_ref")
    if isinstance(rec_base, str) and rec_base.strip() and rec_base.strip() not in (state.base_ref, state.base_sha):
        raise PipelineError(
            f"Cannot resume verified checkpoint: receipt base_ref ({rec_base!r}) does not match state base ({state.base_ref!r})"
        )

    reviewer_model = str(raw.get("reviewer_model") or "")
    reachability = str(raw.get("caller_reachability") or "unverified")
    summary = str(raw.get("summary") or "")
    findings = raw.get("findings") if isinstance(raw.get("findings"), list) else []
    return ReviewStageResult(
        passed=True,
        verdict="SHIP",
        receipt_path=receipt_path,
        summary=summary,
        reviewer_model=reviewer_model,
        caller_reachability=reachability,
        findings=findings,
        verify_errors=[],
        payload=raw,
    )


def _load_verified_angle_b_stage(
    state: RunState,
    options: RunOptions,
    *,
    live_head: str,
    effective_tier: str,
    last_attempt: AttemptRecord,
) -> AngleBStageResult:
    receipt_path = (state.review_angle_b_receipt_path or "").strip()
    if not receipt_path or not os.path.isfile(receipt_path):
        raise PipelineError(
            f"Cannot resume verified checkpoint: Angle B receipt not found ({receipt_path or 'missing'})"
        )
    if (
        options.allow_same_model
        and not options.coder_model
        and last_attempt.coder_model_used in (None, "", "custom", "auto", "claude", "codex", "gemini")
    ):
        expected_author: str | None = "unspecified"
    else:
        expected_author = last_attempt.coder_model_used or options.coder_model
    vres = verify_angle_b_receipt(
        receipt_path,
        live_head=live_head,
        author_model=expected_author,
        effective_tier=effective_tier,
        allow_same_model=options.allow_same_model,
        expected_base_refs=(state.base_ref, state.base_sha),
    )
    if not vres.passed:
        err_summary = "; ".join(vres.errors[:5])
        raise PipelineError(
            f"Cannot resume verified checkpoint: Angle B receipt verification failed ({err_summary})"
        )
    try:
        with open(receipt_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        raise PipelineError(
            f"Cannot resume verified checkpoint: failed to read Angle B receipt {receipt_path}: {exc}"
        ) from exc
    return AngleBStageResult(
        passed=True,
        dropped=False,
        verdict=vres.verdict or "APPROVE",
        score_total=vres.score_total if vres.score_total is not None else vres.min_score,
        min_score=vres.min_score,
        receipt_path=receipt_path,
        summary=vres.summary,
        reviewer_model=vres.reviewer_model or "unspecified",
        vetoes=list(vres.vetoes),
        blocking_issues=list(vres.blocking_issues),
        subtraction_suggestions=list(vres.subtraction_suggestions),
        verify_errors=[],
        payload=raw if isinstance(raw, dict) else {},
        effective_max=vres.effective_max,
        nits=vres.nits,
        scores=vres.scores,
    )


_DISCLOSURE_PLACES = {
    "either": "the PR body or a commit trailer",
    "pr_body": "the PR body",
    "commit_trailer": "a commit trailer",
}


def _disclosure_human_action_note(ai_policy: AiPolicyConfig | None) -> str:
    """Return a checklist entry when the human author must supply a disclosure."""
    if ai_policy is None or ai_policy.disclosure not in ("always", "if_used"):
        return ""
    return (
        "## Human action required\n\n"
        f"- [ ] Before submitting, fill in `{ai_policy.marker}` in "
        f"{_DISCLOSURE_PLACES[ai_policy.location]}, in your own words."
    )


_MECHANICAL_PREFIXES = (
    "CHECK_",
    "REPRO_",
    "TEST_CMD_",
    "FIX_AGENT_",
    "UNTRUSTED_",
    "NO_PRODUCTION_DIFF",
    "ZERO_PROD_FILES",
    "WORKTREE_",
)
_NIT_PREFIX_RE = re.compile(
    r"^\s*(?:ANGLE_B_SUBTRACT\b|\[nit\]|nit:|REVIEW_FINDING\s+\[[^\]]+\]:\s*\[nit\])",
    re.IGNORECASE,
)
_REVIEW_INFRA_RE = re.compile(r"(?:ANGLE_[AB]|REVIEW)_(?:ERROR|VERIFY_FAILED)\b")
_ANGLE_B_PREFIX_RE = re.compile(r"^ANGLE_B_(?:VETO|BLOCKING|DROP|FIX_FIRST): ")


def _angle_b_effective_max(angle_b_result: AngleBStageResult) -> int:
    """Resolve the score ceiling; the payload wins because commands/run.py omits effective_max."""
    payload = angle_b_result.payload
    section = payload.get("angle_b") if isinstance(payload, dict) else None
    value = section.get("effective_max") if isinstance(section, dict) else None
    return value if type(value) is int and value > 0 else angle_b_result.effective_max


def _read_receipt_fields(state: RunState, path: str | None, *sections: str) -> dict[str, Any]:
    """Best-effort flatten of a persisted receipt (later sections win); {} if missing or malformed."""
    if not path:
        return {}
    try:
        with open(os.path.join(state.repo_root, path), encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    merged = dict(raw)
    for key in sections:
        section = raw.get(key)
        if isinstance(section, dict):
            merged.update(section)
    return merged


def _attempt_round(att: AttemptRecord, idx: int) -> int:
    return getattr(att, "round_num", None) or getattr(att, "round", None) or idx + 1


def _attempt_angle_b_fields(state: RunState, attempts: Sequence[AttemptRecord], idx: int) -> dict[str, Any]:
    path = attempts[idx].review_angle_b_receipt_path
    if any(later.review_angle_b_receipt_path == path for later in attempts[idx + 1 :]):
        return {}  # Overwritten by a later round: never attribute its text to this one.
    return _read_receipt_fields(state, path, "review", "angle_b")


def _attempt_details(state: RunState, attempts: Sequence[AttemptRecord]) -> list[dict[str, Any]]:
    """Merge recorded blocking reasons with persisted receipts; reviewer text is never rewritten."""
    reviewed_idx = max((i for i, a in enumerate(attempts) if a.review_verdict), default=len(attempts) - 1)
    details: list[dict[str, Any]] = []
    for idx, att in enumerate(attempts):
        reasons = text_items(att.blocking_reasons)
        mechanical = [r for r in reasons if r.startswith(_MECHANICAL_PREFIXES)]
        nits = [r for r in reasons if _NIT_PREFIX_RE.search(r)]
        recorded = [r for r in reasons if r not in mechanical and r not in nits]
        blockers = list(recorded)
        dissent: list[str] = []
        angle_a = _read_receipt_fields(state, state.review_receipt_path, "review") if idx == reviewed_idx else {}
        angle_b = _attempt_angle_b_fields(state, attempts, idx)
        for fields, approved in ((angle_a, "SHIP"), (angle_b, "APPROVE")):
            rejected = fields.get("verdict") not in (None, approved)
            for key in ("dissent_verbatim", "vetoes", "blocking_issues"):
                dissent += text_items(fields.get(key))
            if rejected:
                dissent += text_items(fields.get("summary"))
            nits += text_items(fields.get("nits"))
            findings = fields.get("findings")
            for finding in findings if isinstance(findings, list) else []:
                reason = finding.get("reason") if isinstance(finding, dict) else None
                if not isinstance(reason, str) or not reason.strip():
                    continue
                line = finding.get("line")
                loc = f"{finding.get('file') or '(unknown file)'}{f':{line}' if type(line) is int else ''}"
                if finding.get("severity") == "nit":
                    nits.append(f"{loc}: {reason}")
                elif rejected:
                    dissent.append(reason)
                    if not any(reason in blocker for blocker in blockers):
                        blockers.append(f"{loc}: {reason}")
        for reason in recorded:
            text = _ANGLE_B_PREFIX_RE.sub("", reason)
            if not _REVIEW_INFRA_RE.match(reason) and not any(quoted in text for quoted in dissent):
                dissent.append(text)
        details.append(
            {
                "round": _attempt_round(att, idx),
                "head_sha": getattr(att, "head_sha", None),
                "check_errors": list(dict.fromkeys([*text_items(getattr(att, "check_errors", None)), *mechanical])),
                "review_blockers": list(dict.fromkeys(blockers)),
                "review_nits": list(dict.fromkeys(nits)),
                "reviewer_dissent_verbatim": list(dict.fromkeys(dissent)),
            }
        )
    return details


def _controversy_entries(
    state: RunState,
    last_attempt: AttemptRecord,
    review_result: ReviewStageResult,
    angle_b_result: AngleBStageResult | None,
) -> list[dict[str, Any]]:
    """Build banner entries from every attempt, overlaying live results on the last round."""
    attempts = list(state.attempts)
    if last_attempt not in attempts:
        attempts.append(last_attempt)
    run_max = _angle_b_effective_max(angle_b_result) if angle_b_result is not None else None
    entries: list[dict[str, Any]] = []
    for idx, (att, detail) in enumerate(zip(attempts, _attempt_details(state, attempts))):
        angle_b = _attempt_angle_b_fields(state, attempts, idx)
        is_live_round = run_max is not None and idx == len(attempts) - 1
        eff = run_max if is_live_round else angle_b.get("effective_max")
        entries.append(
            {
                "round_num": detail["round"],
                "score_total": att.review_angle_b_score,
                "effective_max": eff if type(eff) is int and eff > 0 else 100,
                "summary": text_items(angle_b.get("summary")),
                "verdict": att.review_verdict,
                "angle_b_verdict": att.review_angle_b_verdict,
                "vetoes": angle_b.get("vetoes"),
                "blocking_issues": angle_b.get("blocking_issues"),
                "dissent_verbatim": detail["reviewer_dissent_verbatim"],
            }
        )
    last = entries[-1]
    if angle_b_result is not None:
        last.update(
            score_total=angle_b_result.score_total,
            effective_max=run_max if run_max is not None else 100,
            summary=text_items(angle_b_result.summary),
            angle_b_verdict=angle_b_result.verdict,
            vetoes=angle_b_result.vetoes,
            blocking_issues=angle_b_result.blocking_issues,
        )
    angle_a = _read_receipt_fields(state, review_result.receipt_path or state.review_receipt_path, "review")
    last.update(
        verdict=review_result.verdict,
        caller_reachability=review_result.caller_reachability,
        failure_mode_hits=getattr(review_result, "failure_mode_hits", None) or angle_a.get("failure_mode_hits"),
        summary=[*text_items(getattr(review_result, "summary", None) or angle_a.get("summary")), *last["summary"]],
    )
    return entries


_MARKDOWN_HEADING_RE = re.compile(r"^([ \t]{0,3})(#{1,6})(?=[ \t]|$)", re.MULTILINE)


def render_pr_draft(
    state: RunState,
    *,
    coder_summary: str,
    diff_stat: str,
    check_result: CheckResult,
    review_result: ReviewStageResult,
    options: RunOptions,
    last_attempt: AttemptRecord,
    angle_b_result: AngleBStageResult | None = None,
    effective_lane: str = "fast",
    effective_tier: str = "L1",
    ai_policy: AiPolicyConfig | None = None,
    changed_files: Sequence[str] | None = None,
) -> str:
    """Deterministically synthesize a ready-to-review PR draft Markdown document (zero LLM calls)."""
    issue_line = f"Fixes {state.brief.issue_url}\n\n" if state.brief.issue_url else ""
    effective_test_cmd = options.test_cmd or state.brief.test_cmd
    if effective_test_cmd and last_attempt.test_exit_code is not None:
        regression_line = f"- **Regression test command:** `{effective_test_cmd}` -> exit code `{last_attempt.test_exit_code}`\n"
    else:
        regression_line = ""
    if angle_b_result is not None:
        review_lane_line = (
            f"- **Review lane:** `dual ({effective_tier})` — **Angle B (strict maintainer):** "
            f"`{angle_b_result.verdict}` (score `{angle_b_result.score_total}/{_angle_b_effective_max(angle_b_result)}`, "
            f"reviewer=`{angle_b_result.reviewer_model}`)\n"
        )
        angle_b_receipt_line = f"> - **Angle B receipt:** `{angle_b_result.receipt_path}`\n"
    else:
        review_lane_line = f"- **Review lane:** `{effective_lane}` ({effective_tier})\n"
        angle_b_receipt_line = ""
    author_model_disp = last_attempt.coder_model_used or options.coder_model or "unspecified"
    m = check_result.metrics
    note = _disclosure_human_action_note(ai_policy)
    human_written = ai_policy is not None and ai_policy.description == "human_written"
    template = PR_FACTS_TEMPLATE if human_written else PR_DRAFT_TEMPLATE
    red_tail = redact_sensitive_text(
        _relativize_worktree_paths(state.repro_red_output_tail or "(no output)", state.worktree_path)
    )
    def _pub(val: str) -> str:
        return _sanitize_public(val, state.worktree_path)

    file_list = list(changed_files or ())
    rendered = template.format(
        title=_pub(state.brief.title),
        issue_line=issue_line,
        coder_summary=_MARKDOWN_HEADING_RE.sub(r"\1\\\2", _pub(coder_summary)),
        diff_stat=diff_stat,
        changed_files="\n".join(f"- `{path}`" for path in file_list),
        changed_file_count=len(file_list),
        disclosure_note=f"{note}\n" if note else "",
        repro_command=_pub(state.repro_command or "(skipped via --skip-repro)"),
        repro_red_exit_code=state.repro_red_exit_code if state.repro_red_exit_code is not None else "n/a",
        repro_red_output_tail=red_tail,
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
        author_model=author_model_disp,
        reviewer_model=review_result.reviewer_model,
        caller_reachability=review_result.caller_reachability,
        review_lane_line=review_lane_line,
        review_receipt_path=review_result.receipt_path,
        angle_b_receipt_line=angle_b_receipt_line,
        branch_name=state.branch_name or "(detached)",
        worktree_path=state.worktree_path or "(none)",
    )
    if note and not human_written:
        rendered = f"{rendered.rstrip()}\n\n{note}\n"
    if state.usage_ledger:
        rendered = (
            f"{rendered.rstrip()}\n\n"
            f"### Local Token & Cost Usage (not for GitHub PR body)\n\n"
            f"{render_usage_table_markdown(state.usage_ledger)}\n"
        )
    entries = _controversy_entries(state, last_attempt, review_result, angle_b_result)
    banner = build_controversy_banner(_sanitize_public(entries, state.worktree_path))
    if banner:
        rendered = f"{banner}\n\n{rendered}"
    return sanitize_utf8_text(rendered)


def _write_escalation_summary(
    state: RunState,
    state_dir: str,
    *,
    keep_worktree: bool = True,
    worktree_path: str | None = None,
) -> str:
    rel_wt = worktree_path if worktree_path is not None else state.worktree_path

    def _pub(val: Any) -> Any:
        return _sanitize_public(val, rel_wt)

    wt_display = redact_sensitive_text(state.worktree_path) if state.worktree_path else state.worktree_path
    lines = [
        f"# Escalation Summary: {_pub(state.brief.title)}",
        "",
        f"- **Run ID:** `{state.run_id}`",
        f"- **Stop Reason:** `{_pub(state.stop_reason)}`",
        f"- **Branch:** `{_pub(state.branch_name)}`",
        f"- **Worktree:** `{wt_display}`",
        f"- **Locked Repro Command:** `{_pub(state.repro_command)}` (Red exit={state.repro_red_exit_code})",
        "",
        "## Attempts",
    ]
    for att in state.attempts:
        angle_b_part = (
            f", angle_b={att.review_angle_b_verdict}({att.review_angle_b_score}/100)"
            if att.review_angle_b_verdict
            else ""
        )
        lane_part = f", lane={att.review_lane_used}" if att.review_lane_used else ""
        lines.append(
            f"- **Round {att.round_num}:** repro={att.repro_exit_code}, test={att.test_exit_code}, "
            f"check={att.check_verdict or '-'}, review={att.review_verdict or '-'}{angle_b_part}{lane_part}, "
            f"head={att.head_sha or '-'}"
        )
        for reason in att.blocking_reasons:
            lines.append(f"  - {_pub(reason)}")
    if state.usage_ledger:
        lines.extend(["", "## Token & Cost Usage", "", render_usage_table_markdown(state.usage_ledger)])
    footer = (
        "The isolated worktree and branch were preserved for manual inspection."
        if keep_worktree
        else "The isolated worktree was removed because `--no-keep-worktree` was configured."
    )
    lines.extend(["", footer])
    return atomic_write_text(os.path.join(state_dir, "escalation-summary.md"), sanitize_utf8_text("\n".join(lines) + "\n"))


def _budget_reason(state: RunState, options: RunOptions, *, before_stage: bool) -> str | None:
    if options.max_tokens is None and options.max_cost_usd is None:
        return None
    return UsageLedger(state.usage_ledger).check_budget(
        max_tokens=options.max_tokens,
        max_cost_usd=options.max_cost_usd,
        before_stage=before_stage,
    )


def _escalate_budget(
    state: RunState,
    state_dir: str,
    reason: str,
    *,
    resume_phase: str,
) -> PipelineRunResult:
    """Pause cleanly on BUDGET_EXCEEDED while preserving worktree & checkpoint for `--resume`."""
    state.last_completed_phase = resume_phase
    state.phase = "escalated"
    state.stop_reason = reason
    _write_escalation_summary(state, state_dir, keep_worktree=bool(state.worktree_path))
    save_state(state_dir, state)
    return PipelineRunResult(state=state, state_dir=state_dir, exit_code=1)


def _prepare_hydration(state: RunState, state_dir: str, options: RunOptions) -> str:
    """Run (or reload on resume) deterministic zero-token pre-hydration and persist stats/context."""
    if options.hydrate_max_bytes <= 0:
        state.hydration_stats = HydrationResult("", [], [], [], 0, False).to_stats_dict()
        return ""
    hydrated_path = os.path.join(state_dir, HYDRATED_CONTEXT_FILENAME)
    if os.path.isfile(hydrated_path) and isinstance(state.hydration_stats, dict):
        try:
            with open(hydrated_path, "r", encoding="utf-8", errors="replace") as fh:
                existing = fh.read()
            if len(existing.encode("utf-8")) <= options.hydrate_max_bytes:
                return existing
        except OSError:
            pass
    root = state.worktree_path if (state.worktree_path and os.path.isdir(state.worktree_path)) else state.repo_root
    res = hydrate_context(root, state.brief, base_ref=state.base_sha, max_bytes=options.hydrate_max_bytes)
    state.hydration_stats = res.to_stats_dict()
    atomic_write_text(hydrated_path, sanitize_utf8_text(res.context_block))
    return res.context_block


def _hydrated_files_list(state: RunState) -> list[str]:
    if isinstance(state.hydration_stats, dict):
        files = state.hydration_stats.get("files_included")
        if isinstance(files, list):
            return [str(x) for x in files if isinstance(x, str)]
    return []


def _load_triage_facts(state: RunState) -> tuple[list[str], str]:
    triage_path = (state.triage_receipt_path or "").strip()
    if not triage_path or not os.path.isfile(triage_path):
        return [], ""
    try:
        with open(triage_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        triage_obj = raw.get("triage") if isinstance(raw, dict) else None
        if not isinstance(triage_obj, dict):
            return [], ""
        facts: list[str] = []
        plan = triage_obj.get("minimal_fix_plan")
        if isinstance(plan, str) and plan.strip():
            facts.append(f"plan: {plan.strip()}")
        refs = triage_obj.get("evidence_refs")
        if isinstance(refs, list):
            facts.extend(str(r) for r in refs[:4] if isinstance(r, str) and r.strip())
        summary = str(triage_obj.get("summary") or "").strip()
        return facts, summary
    except (OSError, ValueError):
        return [], ""


def _maybe_cleanup_worktree(state: RunState, state_dir: str, options: RunOptions) -> None:
    if not options.keep_worktree and state.worktree_path and os.path.isdir(state.worktree_path):
        remove_worktree(state.repo_root, state.worktree_path, force=True)
        state.worktree_path = None
        save_state(state_dir, state)


STUCK_DIAGNOSTIC_JSON = "stuck-diagnostic.json"
STUCK_DIAGNOSTIC_MD = "stuck-diagnostic.md"

_DIVERGENCE_RE = re.compile(
    r"disputed_contract|design divergence|opposite direction|approach disagreement"
    r"|conflicting contract|architecture mismatch",
    re.IGNORECASE,
)
_HARD_BLOCKERS = (
    "REPRO_STILL_FAILING",
    "TEST_CMD_FAILED",
    "FIX_AGENT_FAILED",
    "FIX_AGENT_TIMED_OUT",
    "REPRO_GREEN_TIMED_OUT",
    "TEST_CMD_TIMED_OUT",
    "ANGLE_B_VETO",
    "ANGLE_B_BLOCKING",
    "UNTRUSTED_SENSITIVE_PATH_MODIFIED",
    "REPRO_TEST_MODIFIED_DURING_FIX",
    "NO_PRODUCTION_DIFF",
    "ZERO_PROD_FILES",
    "WORKTREE_BRANCH_CHANGED",
)
_SOFT_MARKER_RE = re.compile(
    r"^\s*(?:ANGLE_B_SUBTRACT\b|\[nit\]|nit:"
    r"|REVIEW_FINDING\s+\[[^\]]+\]:\s*\[nit\]"
    r"|(?:(?:REVIEW|ANGLE_B)_FIX_FIRST:\s*)?\[?"
    r"(?:style[- ]only(?![\w/.])|false[ _-]positive(?=[\]:])))",
    re.IGNORECASE,
)
_SOFT_CHECK_CODES = frozenset(
    {
        "UNALLOWED_DOC_CHANGES",
        "PROD_NET_LINES",
        "PROD_ADDED_LINES",
        "TEST_NET_LINES",
        "TEST_ADDED_LINES",
        "PROD_NET_BUDGET_EXCEEDED",
        "PROD_ADDED_BUDGET_EXCEEDED",
        "TEST_NET_BUDGET_EXCEEDED",
        "TEST_ADDED_BUDGET_EXCEEDED",
        "NO_LINKED_ISSUE",
        "ON_DEFAULT_BRANCH",
        "MISSING_DISCLOSURE",
        "AI_TRAILER_NOTICE",
    }
)
# Upper-snake or hyphenated rule codes only; the lookarounds skip file names such as CODE_OF_CONDUCT.md.
_RULE_CODE_RE = re.compile(r"(?<![\w/.])[A-Z][A-Z0-9]*(?:[_-][A-Z0-9]+)+(?![\w/]|\.\w)")
_LOCATION_RE = re.compile(
    r"(?<![\w/.@+-])(?P<file>/?(?:[\w.@+-]+/)*[\w.@+-]*\w\.[A-Za-z]\w{0,7})(?![\w/])(?::(?P<line>\d{1,7}))?"
)
_SOURCE_EXTS = frozenset(
    "py pyi js jsx ts tsx go rs java kt c h cc cpp hpp cs rb php swift scala sh sql "
    "md rst txt toml yaml yml json cfg ini html css".split()
)


def _is_soft_blocker(reason: str) -> bool:
    if "CHECK_FAILED" in reason:
        codes = set(_RULE_CODE_RE.findall(reason)) - {"CHECK_FAILED"}
        return bool(codes) and codes <= _SOFT_CHECK_CODES
    return _SOFT_MARKER_RE.search(reason) is not None


def classify_stuck_route(
    state: RunState, *, attempt_details: Sequence[dict[str, Any]] | None = None
) -> tuple[str, str]:
    """Deterministically pick (route, reason) for an escalated run (zero LLM calls)."""
    reasons = [r for att in state.attempts for r in text_items(att.blocking_reasons)]
    dissent = [d for detail in attempt_details or () for d in text_items(detail.get("reviewer_dissent_verbatim"))]
    for text in (*reasons, *dissent):
        if match := _DIVERGENCE_RE.search(text):
            return "direction_divergence", f"recorded dissent cites '{match.group(0).lower()}'"
    for idx, att in enumerate(state.attempts):
        a, b = att.review_verdict, att.review_angle_b_verdict
        if (a == "SHIP" and b in ("FIX_FIRST", "DROP")) or (a in ("FIX_FIRST", "FIX", "DROP") and b == "APPROVE"):
            return "direction_divergence", f"round {_attempt_round(att, idx)}: Angle A said {a}, Angle B said {b}"
    if {"SHIP", "DROP"} <= {att.review_verdict for att in state.attempts}:
        return "direction_divergence", "Angle A verdict flipped between SHIP and DROP across rounds"

    hard = [code for code in _HARD_BLOCKERS if any(code in r for r in reasons)]
    if reasons and not hard and all(_is_soft_blocker(r) for r in reasons):
        return "rule_false_positive", f"all {len(reasons)} blocking reason(s) are nit, style or size/policy rule hits"
    if hard:
        why = f"hard blockers recorded: {', '.join(hard)}"
    elif reasons:
        why = "substantive blockers remain and no direction dispute was recorded"
    else:
        why = "no blocking reasons were recorded"
    return "complexity_stuck", f"{len(state.attempts)} round(s) attempted; {why}"


def _suspect_locations(details: Sequence[dict[str, Any]], worktree_path: str | None) -> list[dict[str, Any]]:
    seen: dict[tuple[str, int | None, str], None] = {}
    for detail in details:
        for source, key in (("check", "check_errors"), ("review", "review_blockers")):
            for text in detail[key]:
                for match in _LOCATION_RE.finditer(_relativize_worktree_paths(text, worktree_path)):
                    file, line = match["file"], match["line"]
                    if "/" in file or file.rsplit(".", 1)[1].lower() in _SOURCE_EXTS:
                        seen[(file, int(line) if line else None, source)] = None
    return [{"file": file, "line": line, "source": source} for file, line, source in seen]


def _next_action_options(route: str, state: RunState, state_dir: str) -> list[dict[str, str]]:
    resumable = state.phase not in TERMINAL_RUN_PHASES or is_budget_exceeded_stop(state)
    safe_state_hint = "<state-dir>"
    resume = (
        f"no-slop-pr run --resume {shlex.quote(safe_state_hint)}"
        if resumable
        else "Start a new no-slop-pr run with a corrected or smaller slice (this run is terminal and cannot be continued)"
    )
    issue = state.brief.issue_url or "the linked Issue"
    worktree = f"cd {shlex.quote(redact_sensitive_text(state.worktree_path))}" if state.worktree_path else ""
    if route == "direction_divergence":
        options = [
            (
                "A",
                "Keep the current approach: confirm the implemented contract in the Issue, then resume"
                if resumable
                else "Keep the current approach: confirm the implemented contract in the Issue, then start a new run",
                resume,
            ),
            (
                "B",
                "Take the opposite approach: restate the expected behavior in the Issue to match the dissent",
                f"Update {issue}, then start a fresh no-slop-pr run",
            ),
        ]
    elif route == "rule_false_positive":
        options = [
            (
                "A",
                "Inspect the rule and, if it is wrong, update the base-branch config in its own PR; "
                "never weaken it from the feature branch",
                "git switch <base-branch>",
            ),
            (
                "B",
                "Re-run check after confirming every blocker is a false positive",
                f"{worktree} && no-slop-pr check" if worktree else "no-slop-pr check",
            ),
        ]
    else:
        branch = f"git switch {shlex.quote(state.branch_name)}" if state.branch_name else "(worktree not preserved)"
        where = "in the preserved worktree" if state.worktree_path else "on a fresh branch from the base commit"
        options = [
            (
                "A",
                "Retry once with a stronger coder model or higher effort"
                if resumable
                else "Start a new run with a stronger coder model, higher effort, or a narrower slice",
                resume,
            ),
            (
                "B",
                "Split the work into a smaller slice",
                "Open a narrower Issue for one suspect location, then start a new no-slop-pr run for it",
            ),
            ("C", f"Take over manually {where}", worktree or branch),
        ]
    return [{"id": id_, "label": label, "command_hint": hint} for id_, label, hint in options]


def build_stuck_diagnostic(state: RunState, state_dir: str, *, worktree_path: str | None = None) -> dict[str, Any]:
    """Assemble the schema_version 1 stuck diagnostic from state and on-disk receipts (zero LLM calls)."""
    rel_wt = worktree_path if worktree_path is not None else state.worktree_path
    details = _attempt_details(state, state.attempts)
    route, route_reason = classify_stuck_route(state, attempt_details=details)
    return {
        "schema_version": 1,
        "run_id": state.run_id,
        "route": route,
        "route_reason": route_reason,
        "repro_locked": {
            "command": state.repro_command,
            "red_exit_code": state.repro_red_exit_code,
            "files_sha256": dict(sorted(state.repro_files.items())),
        },
        "attempts": details,
        "suspect_locations": _suspect_locations(details, rel_wt),
        "next_action_options": _next_action_options(route, state, state_dir),
        "slice_context": None,
    }


def render_stuck_diagnostic_markdown(diag: dict[str, Any]) -> str:
    """Render a build_stuck_diagnostic() payload as Markdown."""
    repro = diag["repro_locked"]
    lines = [
        "# Stuck Diagnostic",
        "",
        f"- **Run:** `{diag['run_id']}`",
        f"- **Route:** `{diag['route']}`",
        f"- **Why:** {diag['route_reason']}",
        f"- **Locked repro:** `{repro['command'] or '(none)'}` (red exit code `{repro['red_exit_code']}`)",
        *(f"  - `{path}` sha256 `{digest}`" for path, digest in repro["files_sha256"].items()),
        "",
        "## Attempts",
    ]
    for att in diag["attempts"]:
        lines += ["", f"### Round {att['round']} (head `{att['head_sha'] or 'n/a'}`)", ""]
        for title, key in (
            ("Check errors", "check_errors"),
            ("Review blockers", "review_blockers"),
            ("Nits (non-blocking)", "review_nits"),
        ):
            lines.append(f"- **{title}:** {len(att[key]) or 'none'}")
            lines += ["  - " + item.replace("\n", "\n    ") for item in att[key]]
        if att["reviewer_dissent_verbatim"]:
            lines += ["", "**Reviewer dissent (verbatim):**"]
            for text in att["reviewer_dissent_verbatim"]:
                lines += ["", *quote_verbatim(text)]
    lines += ["", "## Suspect locations", ""]
    lines += [
        f"- `{loc['file']}{'' if loc['line'] is None else ':' + str(loc['line'])}` ({loc['source']})"
        for loc in diag["suspect_locations"]
    ] or ["- none parsed"]
    lines += ["", "## Next actions", ""]
    for option in diag["next_action_options"]:
        lines += [f"- **{option['id']}.** {option['label']}", f"  - `{option['command_hint']}`"]
    return "\n".join(lines) + "\n"


def _write_stuck_diagnostic(
    state: RunState, state_dir: str, *, worktree_path: str | None = None
) -> tuple[str, str]:
    rel_wt = worktree_path if worktree_path is not None else state.worktree_path
    diag = _sanitize_public(
        sanitize_json_value(build_stuck_diagnostic(state, state_dir, worktree_path=rel_wt)),
        rel_wt,
    )
    json_path = os.path.join(state_dir, STUCK_DIAGNOSTIC_JSON)
    md_path = os.path.join(state_dir, STUCK_DIAGNOSTIC_MD)
    atomic_write_text(json_path, sanitize_utf8_text(json.dumps(diag, indent=2, ensure_ascii=False) + "\n"))
    atomic_write_text(md_path, sanitize_utf8_text(render_stuck_diagnostic_markdown(diag)))
    return json_path, md_path


def _escalate_run(state: RunState, state_dir: str, options: RunOptions, reason: str = "MAX_ROUNDS_EXCEEDED") -> PipelineRunResult:
    state.phase = "escalated"
    state.stop_reason = reason
    orig_worktree_path = state.worktree_path
    if not options.keep_worktree and state.worktree_path and os.path.isdir(state.worktree_path):
        remove_worktree(state.repo_root, state.worktree_path, force=True)
        state.worktree_path = None
    save_state(state_dir, state)
    _write_escalation_summary(state, state_dir, keep_worktree=options.keep_worktree, worktree_path=orig_worktree_path)
    _write_stuck_diagnostic(state, state_dir, worktree_path=orig_worktree_path)
    return PipelineRunResult(state=state, state_dir=state_dir, exit_code=1)


def _fail_run(state: RunState, state_dir: str, reason: str) -> PipelineRunResult:
    state.phase = "failed"
    state.stop_reason = reason
    save_state(state_dir, state)
    return PipelineRunResult(state=state, state_dir=state_dir, exit_code=1)


def _finalize_completed_run(
    state: RunState,
    state_dir: str,
    worktree: str,
    options: RunOptions,
    *,
    coder_summary: str,
    check_res: CheckResult,
    review_res: ReviewStageResult,
    last_attempt: AttemptRecord,
    angle_b_res: AngleBStageResult | None = None,
    effective_lane: str = "fast",
    effective_tier: str = "L1",
    cfg: Config | None = None,
) -> PipelineRunResult:
    try:
        changed_files = list_committed_changed_paths(worktree, state.base_sha, "HEAD")
    except GitError:
        changed_files = []
    draft_md = render_pr_draft(
        state,
        coder_summary=coder_summary,
        diff_stat=_git_diff_stat(worktree, state.base_sha),
        check_result=check_res,
        review_result=review_res,
        options=options,
        last_attempt=last_attempt,
        angle_b_result=angle_b_res,
        effective_lane=effective_lane,
        effective_tier=effective_tier,
        ai_policy=cfg.ai_policy if cfg is not None else None,
        changed_files=changed_files,
    )
    draft_path = atomic_write_text(os.path.join(state_dir, "pr-draft.md"), sanitize_utf8_text(draft_md))
    state.pr_draft_path = draft_path
    state.phase = "completed"
    state.stop_reason = None
    save_state(state_dir, state)
    _maybe_cleanup_worktree(state, state_dir, options)
    return PipelineRunResult(state=state, state_dir=state_dir, exit_code=0)


def _drop_run(state: RunState, state_dir: str, options: RunOptions, reason: str) -> PipelineRunResult:
    state.phase = "dropped"
    state.stop_reason = reason
    if state.worktree_path and options.cleanup_on_drop and os.path.isdir(state.worktree_path):
        remove_worktree(state.repo_root, state.worktree_path, force=True)
        state.worktree_path = None
    save_state(state_dir, state)
    return PipelineRunResult(state=state, state_dir=state_dir, exit_code=1)


def run_pipeline(
    state: RunState,
    options: RunOptions,
    runners: StageRunners,
) -> PipelineRunResult:
    """Execute the deterministic Blueprint Bug-to-PR pipeline from `state.phase`."""
    if options.review_lane not in VALID_REVIEW_LANES:
        raise PipelineError(
            f"Invalid --review-lane {options.review_lane!r}; expected one of {', '.join(VALID_REVIEW_LANES)}"
        )
    het_err = check_heterogeneity(
        options.coder_model,
        options.reviewer_model,
        allow_same_model=options.allow_same_model,
    )
    if het_err:
        raise PipelineError(het_err)
    effective_angle_b_model = options.angle_b_model if options.angle_b_model is not None else options.reviewer_model
    if effective_angle_b_model is not None:
        ab_het = check_heterogeneity(
            options.coder_model,
            effective_angle_b_model,
            allow_same_model=options.allow_same_model,
            coder_label="--coder-model",
            reviewer_label="--angle-b-model",
        )
        if ab_het:
            raise PipelineError(ab_het)
    if options.coder_retry_model is not None:
        if is_placeholder_model(options.coder_retry_model):
            raise PipelineError(
                f"--coder-retry-model {options.coder_retry_model!r} is a placeholder; specify a real model id"
            )
        retry_het = check_heterogeneity(
            options.coder_retry_model,
            options.reviewer_model,
            allow_same_model=options.allow_same_model,
            coder_label="--coder-retry-model",
            reviewer_label="--reviewer-model",
        )
        if retry_het:
            raise PipelineError(retry_het)
        if effective_angle_b_model is not None:
            retry_ab_het = check_heterogeneity(
                options.coder_retry_model,
                effective_angle_b_model,
                allow_same_model=options.allow_same_model,
                coder_label="--coder-retry-model",
                reviewer_label="--angle-b-model",
            )
            if retry_ab_het:
                raise PipelineError(retry_ab_het)

    state_dir = options.state_dir
    cfg = load_config(
        state.repo_root,
        base_ref=state.base_ref,
        config_path=options.config_path,
        profile_override=options.profile,
        no_config=options.no_config,
    )
    if cfg.ai_policy.contribution == "forbidden":
        return PipelineRunResult(state=state, state_dir=state_dir, exit_code=1)
    effective_test_cmd = options.test_cmd or state.brief.test_cmd
    effective_setup_cmd = (options.setup_cmd if options.setup_cmd is not None else cfg.run.setup_cmd).strip()
    effective_issue_policy = options.issue_policy or cfg.run.issue_policy
    protected_paths = cfg.run.protected_paths
    strip_env = state.brief.trust == "untrusted"

    resuming_from_budget = is_budget_exceeded_stop(state)
    resume_phase = effective_resume_phase(state)
    rank = _PHASE_RANK.get(resume_phase)
    if rank is None:
        raise PipelineError(f"Cannot execute pipeline from phase {state.phase!r}")

    if resuming_from_budget:
        if b_reason := _budget_reason(state, options, before_stage=(resume_phase != "verified")):
            return _escalate_budget(state, state_dir, b_reason, resume_phase=resume_phase)
        state.phase = resume_phase
        state.stop_reason = None
        save_state(state_dir, state)
    elif state.stop_reason == "INTERRUPTED":
        state.stop_reason = None

    try:
        hydrated_context = ""
        if rank < 5:
            hydrated_context = _prepare_hydration(state, state_dir, options)

        if rank == 0:
            save_state(state_dir, state)

        # Phase 1: Triage (read-only, independent of coder, before creating any worktree)
        if rank < 1:
            if options.skip_triage:
                state.phase = "triaged"
                state.last_completed_phase = "triaged"
                save_state(state_dir, state)
            else:
                if b_reason := _budget_reason(state, options, before_stage=True):
                    return _escalate_budget(state, state_dir, b_reason, resume_phase="init")
                triage_options = replace(options, hydrated_context=hydrated_context)
                try:
                    triage_res = runners.triage_fn(state.repo_root, state.brief, cfg, triage_options, state_dir)
                except (AgentError, GitError) as exc:
                    if isinstance(exc, AgentError) and exc.usage is not None:
                        state.usage_ledger.append(exc.usage)
                        if b_reason := _budget_reason(state, options, before_stage=False):
                            return _escalate_budget(state, state_dir, b_reason, resume_phase="init")
                    return _fail_run(state, state_dir, f"TRIAGE_ERROR: {exc}")
                if triage_res.usage is not None:
                    state.usage_ledger.append(triage_res.usage)
                state.triage_receipt_path = triage_res.receipt_path
                if not triage_res.passed:
                    state.phase = "dropped"
                    state.stop_reason = f"TRIAGE_{triage_res.verdict}: {triage_res.summary}"
                    if state.worktree_path and options.cleanup_on_drop and os.path.isdir(state.worktree_path):
                        remove_worktree(state.repo_root, state.worktree_path, force=True)
                        state.worktree_path = None
                    save_state(state_dir, state)
                    return PipelineRunResult(state=state, state_dir=state_dir, exit_code=1)
                triage_obj = triage_res.payload.get("triage") if isinstance(triage_res.payload, dict) else None
                triage_tier = triage_obj.get("complexity_tier") if isinstance(triage_obj, dict) else None
                if isinstance(triage_tier, str) and triage_tier in VALID_TIERS:
                    state.run_options["complexity_tier"] = triage_tier
                triage_facts, triage_summary = _load_triage_facts(state)
                save_handoff(
                    state_dir,
                    "triage-to-repro",
                    StageHandoff(
                        from_stage="triage",
                        to_stage="repro",
                        round_num=0,
                        target_files=_hydrated_files_list(state),
                        confirmed_facts=triage_facts,
                        invariants=["Leave production code untouched during reproduction", "Zero flaky sleeps"],
                        summary=triage_summary or triage_res.summary,
                    ),
                )
                state.phase = "triaged"
                state.last_completed_phase = "triaged"
                save_state(state_dir, state)
                if b_reason := _budget_reason(state, options, before_stage=False):
                    return _escalate_budget(state, state_dir, b_reason, resume_phase="triaged")

        # Phase 2: Isolate in an off-repo git worktree on a dedicated feature branch
        if rank < 2:
            if not _can_reuse_existing_worktree(state):
                create_worktree(state.repo_root, options.worktree_dir, options.branch_name, state.base_sha)
                state.worktree_path = os.path.realpath(options.worktree_dir)
                state.branch_name = options.branch_name
                save_state(state_dir, state)
            if not state.worktree_path:
                raise PipelineError("Worktree path is missing after isolation")
            if effective_setup_cmd:
                try:
                    setup_res = run_local_command(
                        effective_setup_cmd,
                        state.worktree_path,
                        options.cmd_timeout,
                        strip_sensitive_env=strip_env,
                    )
                except AgentError as exc:
                    return _fail_run(state, state_dir, f"SETUP_CMD_ERROR: {exc}")
                _write_log(state_dir, "setup-cmd.log", header=f"setup: {effective_setup_cmd}", res=setup_res)
                if setup_res.timed_out:
                    return _fail_run(state, state_dir, f"SETUP_CMD_TIMED_OUT ({options.cmd_timeout}s)")
                if setup_res.exit_code != 0:
                    return _fail_run(
                        state,
                        state_dir,
                        f"SETUP_CMD_FAILED (exit {setup_res.exit_code}): {_tail_exec(setup_res)}",
                    )
                setup_branch_err = _verify_expected_branch(state.worktree_path, state.branch_name)
                if setup_branch_err:
                    return _fail_run(state, state_dir, setup_branch_err)
                try:
                    setup_changed = list_worktree_changed_paths(state.worktree_path, state.base_sha)
                except GitError as exc:
                    return _fail_run(state, state_dir, f"SETUP_CMD_GIT_ERROR: {exc}")
                bad_setup_paths = check_untrusted_sensitive_paths(
                    setup_changed,
                    trust=state.brief.trust,
                    protected_paths=protected_paths,
                )
                if bad_setup_paths:
                    return _fail_run(
                        state,
                        state_dir,
                        f"UNTRUSTED_SENSITIVE_PATH_MODIFIED: {', '.join(bad_setup_paths)}",
                    )
            if options.verify_baseline and effective_test_cmd:
                try:
                    base_res = run_local_command(
                        effective_test_cmd,
                        state.worktree_path,
                        options.cmd_timeout,
                        strip_sensitive_env=strip_env,
                    )
                except AgentError as exc:
                    return _fail_run(state, state_dir, f"BASELINE_TESTS_ERROR: {exc}")
                _write_log(state_dir, "baseline-test.log", header=f"baseline: {effective_test_cmd}", res=base_res)
                if base_res.timed_out:
                    return _fail_run(state, state_dir, f"BASELINE_TESTS_TIMED_OUT ({options.cmd_timeout}s)")
                if base_res.exit_code != 0:
                    return _fail_run(state, state_dir, f"BASELINE_TESTS_FAILED (exit {base_res.exit_code})")
            state.phase = "isolated"
            state.last_completed_phase = "isolated"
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
                state.last_completed_phase = "reproduced"
                save_state(state_dir, state)
            elif explicit_repro:
                repro_info = inspect_repro_command(explicit_repro, worktree, options.repro_files)
                to_lock = list(repro_info.locked_files)
                if not options.repro_files and not options.allow_repro_edit:
                    if repro_info.missing_repo_paths:
                        return _fail_run(
                            state,
                            state_dir,
                            f"REPRO_NO_LOCKABLE_FILES: explicit --repro-cmd references nonexistent repo path(s): "
                            f"{', '.join(repro_info.missing_repo_paths)}; fix the path or pass --repro-file <path> or --allow-repro-edit",
                        )
                    if (
                        not to_lock
                        and not repro_info.is_inline
                        and not repro_info.has_external_script
                        and repro_info.commands_executable
                    ):
                        return _fail_run(
                            state,
                            state_dir,
                            "REPRO_NO_LOCKABLE_FILES: explicit --repro-cmd yielded 0 lockable repo files; "
                            "pass --repro-file <path> to lock the reproduction file(s) explicitly or --allow-repro-edit to opt out",
                        )
                try:
                    cmd_res = run_local_command(
                        explicit_repro,
                        worktree,
                        options.cmd_timeout,
                        strip_sensitive_env=strip_env,
                    )
                except AgentError as exc:
                    return _fail_run(state, state_dir, f"REPRO_CMD_ERROR: {exc}")
                _write_log(state_dir, "repro-red.log", header=f"repro-red: {explicit_repro}", res=cmd_res)
                if cmd_res.timed_out:
                    return _fail_run(state, state_dir, f"REPRO_CMD_TIMED_OUT ({options.cmd_timeout}s)")
                if cmd_res.exit_code in (126, 127):
                    return _fail_run(
                        state,
                        state_dir,
                        f"REPRO_COMMAND_NOT_EXECUTABLE (exit {cmd_res.exit_code}): {_tail_exec(cmd_res)}",
                    )
                if cmd_res.exit_code == 0:
                    return _fail_run(state, state_dir, "REPRO_DID_NOT_FAIL")
                if (
                    not to_lock
                    and not repro_info.is_inline
                    and not repro_info.has_external_script
                    and not options.repro_files
                    and not options.allow_repro_edit
                ):
                    return _fail_run(
                        state,
                        state_dir,
                        "REPRO_NO_LOCKABLE_FILES: explicit --repro-cmd yielded 0 lockable repo files; "
                        "pass --repro-file <path> to lock the reproduction file(s) explicitly or --allow-repro-edit to opt out",
                    )
                try:
                    post_exp_raw = list_worktree_changed_paths(worktree, state.base_sha)
                    bad_exp_paths = check_untrusted_sensitive_paths(
                        post_exp_raw,
                        trust=state.brief.trust,
                        protected_paths=protected_paths,
                    )
                    if bad_exp_paths:
                        return _fail_run(
                            state,
                            state_dir,
                            f"UNTRUSTED_SENSITIVE_PATH_MODIFIED: {', '.join(bad_exp_paths)}",
                        )
                    prod_exp = _check_repro_prod_modifications(worktree, state.base_sha, post_exp_raw)
                    if prod_exp:
                        return _fail_run(state, state_dir, f"REPRO_MODIFIED_PROD_CODE: {', '.join(prod_exp)}")
                    locked_hashes = hash_files(worktree, to_lock) if to_lock else {}
                except GitError as exc:
                    return _fail_run(state, state_dir, f"REPRO_HASH_ERROR: {exc}")
                state.repro_command = explicit_repro
                state.repro_files = locked_hashes
                state.repro_red_exit_code = cmd_res.exit_code
                state.repro_red_output_tail = _relativize_worktree_paths(_tail_exec(cmd_res), worktree)
                state.phase = "reproduced"
                state.last_completed_phase = "reproduced"
                save_state(state_dir, state)
            else:
                if b_reason := _budget_reason(state, options, before_stage=True):
                    return _escalate_budget(state, state_dir, b_reason, resume_phase="isolated")
                triage_facts, triage_summary = _load_triage_facts(state)
                _, triage_to_repro_json = save_handoff(
                    state_dir,
                    "triage-to-repro",
                    StageHandoff(
                        from_stage="triage",
                        to_stage="repro",
                        round_num=0,
                        target_files=_hydrated_files_list(state),
                        confirmed_facts=triage_facts,
                        invariants=["Leave production code untouched during reproduction", "Zero flaky sleeps"],
                        summary=triage_summary or state.brief.title,
                    ),
                )
                try:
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
                        handoff_json=triage_to_repro_json,
                        hydrated_context=hydrated_context,
                    )
                    agent_res = run_coding_agent(coder_adapter, coder_argv, repro_prompt, worktree, options.timeout)
                except AgentError as exc:
                    if exc.usage is not None:
                        state.usage_ledger.append(exc.usage)
                        if b_reason := _budget_reason(state, options, before_stage=False):
                            return _escalate_budget(state, state_dir, b_reason, resume_phase="isolated")
                    return _fail_run(state, state_dir, f"REPRO_AGENT_ERROR: {exc}")
                state.usage_ledger.append(
                    parse_usage_from_output(
                        agent_res.stdout,
                        agent_res.stderr,
                        prompt_chars=len(repro_prompt),
                        stage="repro",
                        round_num=0,
                        model=options.coder_model or coder_adapter,
                        duration_s=agent_res.duration_s,
                    )
                )
                _write_log(state_dir, "repro-agent.log", header=f"repro-agent ({coder_adapter})", res=agent_res)
                if agent_res.timed_out:
                    if b_reason := _budget_reason(state, options, before_stage=False):
                        return _escalate_budget(state, state_dir, b_reason, resume_phase="isolated")
                    return _fail_run(state, state_dir, f"REPRO_AGENT_TIMED_OUT ({options.timeout}s)")
                if agent_res.exit_code != 0:
                    if b_reason := _budget_reason(state, options, before_stage=False):
                        return _escalate_budget(state, state_dir, b_reason, resume_phase="isolated")
                    return _fail_run(state, state_dir, f"REPRO_AGENT_FAILED (exit {agent_res.exit_code})")
                try:
                    repro_data = _parse_repro_agent_json(agent_res.stdout)
                except AgentError as exc:
                    if b_reason := _budget_reason(state, options, before_stage=False):
                        return _escalate_budget(state, state_dir, b_reason, resume_phase="isolated")
                    return _fail_run(state, state_dir, f"REPRO_OUTPUT_INVALID: {exc}")
                if not repro_data["reproduced"]:
                    detail = repro_data["reason_if_not"] or repro_data["summary"] or "agent reported reproduced=false"
                    return _fail_run(state, state_dir, f"REPRO_NOT_REPRODUCED: {detail}")
                repro_cmd = repro_data["repro_command"]
                if not repro_cmd:
                    return _fail_run(state, state_dir, "REPRO_COMMAND_EMPTY")

                branch_err = _verify_expected_branch(worktree, state.branch_name)
                if branch_err:
                    return _fail_run(state, state_dir, branch_err)

                declared_clean: list[str] = []
                for raw_path in repro_data["repro_files"]:
                    try:
                        declared_clean.append(normalize_repo_rel_path(worktree, raw_path))
                    except PipelineError as exc:
                        return _fail_run(state, state_dir, f"REPRO_INVALID_FILE_PATH: {exc}")

                try:
                    raw_changed_repro = list_worktree_changed_paths(worktree, state.base_sha)
                except GitError as exc:
                    return _fail_run(state, state_dir, f"REPRO_GIT_ERROR: {exc}")
                bad_repro_paths = check_untrusted_sensitive_paths(
                    raw_changed_repro,
                    trust=state.brief.trust,
                    protected_paths=protected_paths,
                )
                if bad_repro_paths:
                    return _fail_run(state, state_dir, f"UNTRUSTED_SENSITIVE_PATH_MODIFIED: {', '.join(bad_repro_paths)}")
                prod_touched = _check_repro_prod_modifications(worktree, state.base_sha, raw_changed_repro)
                if prod_touched:
                    return _fail_run(state, state_dir, f"REPRO_MODIFIED_PROD_CODE: {', '.join(prod_touched)}")

                try:
                    cmd_res = run_local_command(
                        repro_cmd,
                        worktree,
                        options.cmd_timeout,
                        strip_sensitive_env=strip_env,
                    )
                except AgentError as exc:
                    return _fail_run(state, state_dir, f"REPRO_CMD_ERROR: {exc}")
                _write_log(state_dir, "repro-red.log", header=f"repro-red: {repro_cmd}", res=cmd_res)
                if cmd_res.timed_out:
                    return _fail_run(state, state_dir, f"REPRO_CMD_TIMED_OUT ({options.cmd_timeout}s)")
                if cmd_res.exit_code in (126, 127):
                    return _fail_run(
                        state,
                        state_dir,
                        f"REPRO_COMMAND_NOT_EXECUTABLE (exit {cmd_res.exit_code}): {_tail_exec(cmd_res)}",
                    )
                if cmd_res.exit_code == 0:
                    return _fail_run(state, state_dir, "REPRO_DID_NOT_FAIL")

                branch_err = _verify_expected_branch(worktree, state.branch_name)
                if branch_err:
                    return _fail_run(state, state_dir, branch_err)

                try:
                    post_raw_changed = list_worktree_changed_paths(worktree, state.base_sha)
                except GitError as exc:
                    return _fail_run(state, state_dir, f"REPRO_GIT_ERROR: {exc}")
                post_bad_paths = check_untrusted_sensitive_paths(
                    post_raw_changed,
                    trust=state.brief.trust,
                    protected_paths=protected_paths,
                )
                if post_bad_paths:
                    return _fail_run(state, state_dir, f"UNTRUSTED_SENSITIVE_PATH_MODIFIED: {', '.join(post_bad_paths)}")
                post_prod_touched = _check_repro_prod_modifications(worktree, state.base_sha, post_raw_changed)
                if post_prod_touched:
                    return _fail_run(state, state_dir, f"REPRO_MODIFIED_PROD_CODE: {', '.join(post_prod_touched)}")

                extra_locked = extract_repro_file_candidates(repro_cmd, worktree, options.repro_files)
                safe_declared = [
                    p
                    for p in _filter_cache_paths(declared_clean)
                    if classify_file(p) == "test" or not file_exists_at_ref(worktree, state.base_sha, p)
                ]
                pre_changed = _filter_cache_paths(raw_changed_repro)
                to_lock = sorted(set(safe_declared) | set(pre_changed) | set(extra_locked))
                try:
                    locked_hashes = hash_files(worktree, to_lock) if to_lock else {}
                except GitError as exc:
                    return _fail_run(state, state_dir, f"REPRO_HASH_ERROR: {exc}")
                state.repro_command = repro_cmd
                state.repro_files = locked_hashes
                state.repro_red_exit_code = cmd_res.exit_code
                state.repro_red_output_tail = _relativize_worktree_paths(_tail_exec(cmd_res), worktree)
                state.phase = "reproduced"
                state.last_completed_phase = "reproduced"
                save_state(state_dir, state)
                if b_reason := _budget_reason(state, options, before_stage=False):
                    return _escalate_budget(state, state_dir, b_reason, resume_phase="reproduced")

        # Phase 5 resume fast-path: `verified` checkpoint -> re-verify HEAD, clean worktree, check, and receipt before finalizing
        if rank == 5:
            if not state.attempts or not state.attempts[-1].head_sha or not state.attempts[-1].head_sha.strip():
                raise PipelineError("Cannot resume verified checkpoint: missing verified attempt head_sha")
            last_attempt = state.attempts[-1]
            branch_err = _verify_expected_branch(worktree, state.branch_name)
            if branch_err:
                raise PipelineError(f"Cannot resume verified checkpoint: {branch_err}")
            try:
                dirty_entries = _list_dirty_non_cache_entries(worktree)
            except PipelineError as exc:
                raise PipelineError(f"Cannot resume verified checkpoint: {exc}") from exc
            if dirty_entries:
                raise PipelineError("Cannot resume verified checkpoint: worktree is dirty (uncommitted or untracked changes)")
            if "test_cmd" in state.run_options:
                saved_v_test = state.run_options.get("test_cmd")
                expected_v_test = saved_v_test if saved_v_test is not None else state.brief.test_cmd
                if effective_test_cmd != expected_v_test:
                    raise PipelineError(
                        f"Cannot resume verified checkpoint: --test-cmd mismatch "
                        f"(live={effective_test_cmd!r} != checkpoint={expected_v_test!r})"
                    )
            if options.repro_cmd is not None and options.repro_cmd != (state.repro_command or state.brief.repro_cmd):
                raise PipelineError(
                    f"Cannot resume verified checkpoint: --repro-cmd mismatch "
                    f"(live={options.repro_cmd!r} != checkpoint={(state.repro_command or state.brief.repro_cmd)!r})"
                )
            try:
                live_head = resolve_commit_sha(worktree, "HEAD")
                committed_paths = list_committed_changed_paths(worktree, state.base_sha, "HEAD")
            except GitError as exc:
                raise PipelineError(f"Cannot resume verified checkpoint: {exc}") from exc
            expected_head = last_attempt.head_sha.strip()
            if live_head.lower() != expected_head.lower():
                raise PipelineError(
                    f"Cannot resume verified checkpoint: live HEAD ({live_head[:12]}) != "
                    f"verified attempt head_sha ({expected_head[:12]})"
                )
            bad_verified = check_untrusted_sensitive_paths(
                committed_paths,
                trust=state.brief.trust,
                protected_paths=protected_paths,
            )
            if bad_verified:
                raise PipelineError(
                    f"Cannot resume verified checkpoint: UNTRUSTED_SENSITIVE_PATH_MODIFIED: {', '.join(bad_verified)}"
                )
            check_res = run_check(
                worktree,
                _effective_check_config(cfg, state, worktree=worktree, review_lane=options.review_lane),
                base_ref=state.base_sha,
                head_ref="HEAD",
                explicit_config=bool(options.config_path),
                ai_used=True,
                disclosure_blocking=False,
            )
            if not check_res.passed:
                err_summary = "; ".join(f"[{f.code}] {f.message}" for f in check_res.errors[:5])
                raise PipelineError(f"Cannot resume verified checkpoint: check failed ({err_summary})")
            review_res = _load_verified_review_stage(
                state,
                options,
                worktree=worktree,
                cfg=cfg,
                live_head=live_head,
                effective_issue_policy=effective_issue_policy,
            )
            resolved_lane, resolved_tier, _ = resolve_review_lane(
                options.review_lane,
                prod_net=check_res.metrics.prod_net,
                prod_added=check_res.metrics.prod_added,
                prod_files=check_res.metrics.prod_files,
                triage_tier=_resolve_run_tier(state),
            )
            requires_angle_b = state.review_lane_used == "dual" or resolved_lane == "dual"
            angle_b_res: AngleBStageResult | None = None
            if requires_angle_b:
                angle_b_res = _load_verified_angle_b_stage(
                    state,
                    options,
                    live_head=live_head,
                    effective_tier=resolved_tier,
                    last_attempt=last_attempt,
                )
            effective_lane_final = "dual" if requires_angle_b else (state.review_lane_used or resolved_lane)
            summary = state.coder_summary or _compose_overall_coder_summary(state.attempts, state.brief.title)
            return _finalize_completed_run(
                state,
                state_dir,
                worktree,
                options,
                coder_summary=summary,
                check_res=check_res,
                review_res=review_res,
                last_attempt=last_attempt,
                angle_b_res=angle_b_res,
                effective_lane=effective_lane_final,
                effective_tier=resolved_tier,
                cfg=cfg,
            )

        if not state.repro_command and not options.skip_repro:
            raise PipelineError("Cannot enter Fix loop without a locked repro_command")

        # Phase 4: Bounded Fix -> Guards -> Repro Green -> Test -> Post-Exec Guards -> Check -> Cross-Model Review Loop
        primary_coder_adapter, primary_coder_argv = resolve_coding_agent(
            options.coder_agent,
            options.coder_cmd,
            options.coder_model,
            avoid_model=options.reviewer_model,
        )
        has_retry_coder = bool(
            options.coder_retry_model or options.coder_retry_agent or options.coder_retry_cmd
        )
        start_round = len(state.attempts) + 1
        if start_round > options.max_rounds:
            return _escalate_run(state, state_dir, options)

        for round_num in range(start_round, options.max_rounds + 1):
            pre_fix_resume = "reproduced" if not state.attempts else "fixing"
            pending = state.pending_round if isinstance(state.pending_round, dict) else None
            resuming_substage: str | None = None
            if (
                pending is not None
                and pending.get("round_num") == round_num
                and pending.get("substage") in ("fix_committed", "angle_a_passed")
            ):
                p_head = pending.get("head_sha")
                if not isinstance(p_head, str) or not p_head.strip():
                    raise PipelineError("Cannot resume pending round checkpoint: missing head_sha")
                branch_err = _verify_expected_branch(worktree, state.branch_name)
                if branch_err:
                    raise PipelineError(f"Cannot resume pending round checkpoint: {branch_err}")
                try:
                    dirty_entries = _list_dirty_non_cache_entries(worktree)
                except PipelineError as exc:
                    raise PipelineError(f"Cannot resume pending round checkpoint: {exc}") from exc
                if dirty_entries:
                    raise PipelineError("Cannot resume pending round checkpoint: worktree is dirty (uncommitted or untracked changes)")
                if "test_cmd" in pending:
                    expected_test_cmd = pending.get("test_cmd")
                    if effective_test_cmd != expected_test_cmd:
                        raise PipelineError(
                            f"Cannot resume pending round checkpoint: --test-cmd mismatch "
                            f"(live={effective_test_cmd!r} != checkpoint={expected_test_cmd!r})"
                        )
                elif effective_test_cmd is not None:
                    raise PipelineError(
                        "Cannot resume pending round checkpoint: missing persisted test_cmd binding "
                        f"(live test_cmd={effective_test_cmd!r})"
                    )
                live_repro_cmd = state.repro_command or None
                if "repro_command" in pending:
                    expected_repro_cmd = pending.get("repro_command")
                    if live_repro_cmd != expected_repro_cmd:
                        raise PipelineError(
                            f"Cannot resume pending round checkpoint: repro_command mismatch "
                            f"(live={live_repro_cmd!r} != checkpoint={expected_repro_cmd!r})"
                        )
                elif live_repro_cmd is not None:
                    raise PipelineError(
                        "Cannot resume pending round checkpoint: missing persisted repro_command binding "
                        f"(live repro_command={live_repro_cmd!r})"
                    )
                try:
                    live_head = resolve_commit_sha(worktree, "HEAD")
                    committed_paths = list_committed_changed_paths(worktree, state.base_sha, "HEAD")
                except GitError as exc:
                    raise PipelineError(f"Cannot resume pending round checkpoint: {exc}") from exc
                if live_head.lower() != p_head.strip().lower():
                    raise PipelineError(
                        f"Cannot resume pending round checkpoint: live HEAD ({live_head[:12]}) != "
                        f"checkpoint head_sha ({p_head.strip()[:12]})"
                    )
                bad_p = check_untrusted_sensitive_paths(
                    committed_paths,
                    trust=state.brief.trust,
                    protected_paths=protected_paths,
                )
                if bad_p:
                    raise PipelineError(
                        f"Cannot resume pending round checkpoint: UNTRUSTED_SENSITIVE_PATH_MODIFIED: {', '.join(bad_p)}"
                    )
                tampered_p = check_repro_tamper(worktree, state.repro_files, allow_repro_edit=options.allow_repro_edit)
                if tampered_p:
                    raise PipelineError(
                        f"Cannot resume pending round checkpoint: REPRO_TEST_MODIFIED_DURING_FIX: {'; '.join(tampered_p)}"
                    )
                resuming_substage = str(pending["substage"])
                round_coder_model = (
                    str(pending["coder_model_used"])
                    if isinstance(pending.get("coder_model_used"), str) and pending["coder_model_used"].strip()
                    else (options.coder_retry_model if (round_num >= 2 and options.coder_retry_model) else options.coder_model)
                )
                # Keep round_coder_model as None when no explicit coder model was set (for receipt heterogeneity semantics)
                if (
                    options.coder_model is None
                    and (round_num < 2 or options.coder_retry_model is None)
                    and round_coder_model in ("custom", "auto", "claude", "codex", "gemini")
                ):
                    round_coder_model = None
                attempt = AttemptRecord(
                    round_num=round_num,
                    repro_exit_code=pending.get("repro_exit_code") if isinstance(pending.get("repro_exit_code"), int) else None,
                    test_exit_code=pending.get("test_exit_code") if isinstance(pending.get("test_exit_code"), int) else None,
                    check_verdict=pending.get("check_verdict") if isinstance(pending.get("check_verdict"), str) else "PASS",
                    head_sha=live_head,
                    coder_summary=pending.get("coder_summary") if isinstance(pending.get("coder_summary"), str) else None,
                    coder_model_used=(
                        str(pending["coder_model_used"])
                        if isinstance(pending.get("coder_model_used"), str) and pending["coder_model_used"].strip()
                        else (round_coder_model or primary_coder_adapter)
                    ),
                    review_lane_used=pending.get("review_lane") if isinstance(pending.get("review_lane"), str) else None,
                )
                blocking = []
                branch_violation = None
                check_res = run_check(
                    worktree,
                    _effective_check_config(cfg, state, worktree=worktree, review_lane=options.review_lane),
                    base_ref=state.base_sha,
                    head_ref="HEAD",
                    explicit_config=bool(options.config_path),
                    ai_used=True,
                    disclosure_blocking=False,
                )
                attempt.check_verdict = "PASS" if check_res.passed else "FAIL"
                if not check_res.passed:
                    for f in check_res.errors:
                        loc = f"{f.file}:{f.line}: " if f.file and f.line is not None else (f"{f.file}: " if f.file else "")
                        blocking.append(f"CHECK_FAILED [{f.code}] {loc}{f.message}")
            else:
                if b_reason := _budget_reason(state, options, before_stage=True):
                    return _escalate_budget(state, state_dir, b_reason, resume_phase=pre_fix_resume)

                if round_num >= 2 and has_retry_coder:
                    round_coder_agent = options.coder_retry_agent or options.coder_agent
                    round_coder_cmd = (
                        options.coder_retry_cmd
                        if options.coder_retry_cmd is not None
                        else (
                            options.coder_cmd
                            if (round_coder_agent == "custom" and options.coder_agent == "custom")
                            else (None if options.coder_retry_agent is not None else options.coder_cmd)
                        )
                    )
                    round_coder_model = options.coder_retry_model or options.coder_model
                    round_coder_adapter, round_coder_argv = resolve_coding_agent(
                        round_coder_agent,
                        round_coder_cmd,
                        round_coder_model,
                        avoid_model=options.reviewer_model,
                    )
                else:
                    round_coder_model = options.coder_model
                    round_coder_adapter, round_coder_argv = primary_coder_adapter, primary_coder_argv

                state.phase = "fixing"
                state.pending_round = None
                save_state(state_dir, state)

                prev_reasons = list(state.attempts[-1].blocking_reasons) if state.attempts else []
                triage_facts, _ = _load_triage_facts(state)
                fix_invariants = [
                    "Keep fix minimal at the infection origin",
                    (
                        "Editing locked repro files is explicitly allowed"
                        if options.allow_repro_edit
                        else "Do not modify or delete locked repro files"
                    ),
                ]
                if round_num == 1:
                    _, to_fix_handoff_json = save_handoff(
                        state_dir,
                        "repro-to-fix",
                        StageHandoff(
                            from_stage="repro",
                            to_stage="fix",
                            round_num=1,
                            target_files=_hydrated_files_list(state),
                            locked_repro_files=sorted(state.repro_files),
                            repro_cmd=state.repro_command or "",
                            repro_red_exit=state.repro_red_exit_code,
                            confirmed_facts=[
                                *(
                                    [f"Red repro verified (exit {state.repro_red_exit_code})"]
                                    if state.repro_red_exit_code is not None
                                    else []
                                ),
                                *triage_facts[:3],
                            ],
                            invariants=fix_invariants,
                            summary=(state.repro_red_output_tail or state.brief.title)[:240],
                        ),
                    )
                else:
                    _, to_fix_handoff_json = save_handoff(
                        state_dir,
                        f"review-round-{round_num - 1}-to-fix",
                        StageHandoff(
                            from_stage="review",
                            to_stage="fix",
                            round_num=round_num,
                            target_files=_hydrated_files_list(state),
                            locked_repro_files=sorted(state.repro_files),
                            repro_cmd=state.repro_command or "",
                            repro_red_exit=state.repro_red_exit_code,
                            blocking_reasons=prev_reasons,
                            invariants=fix_invariants,
                            summary=f"Round {round_num - 1} blocked ({len(prev_reasons)} reason(s)); address every item.",
                        ),
                    )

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
                    handoff_json=to_fix_handoff_json,
                    hydrated_context=hydrated_context,
                )

                attempt = AttemptRecord(round_num=round_num, coder_model_used=round_coder_model or round_coder_adapter)
                blocking = []
                branch_violation = None

                try:
                    fix_env = {"NO_SLOP_PR_CODER_MODEL": round_coder_model} if round_coder_model else None
                    fix_res = run_coding_agent(
                        round_coder_adapter,
                        round_coder_argv,
                        fix_prompt,
                        worktree,
                        options.timeout,
                        env_overrides=fix_env,
                    )
                except AgentError as exc:
                    if exc.usage is not None:
                        state.usage_ledger.append(exc.usage)
                        if b_reason := _budget_reason(state, options, before_stage=False):
                            return _escalate_budget(state, state_dir, b_reason, resume_phase=pre_fix_resume)
                    blocking.append(f"FIX_AGENT_ERROR: {exc}")
                    fix_res = None

                if fix_res is not None:
                    state.usage_ledger.append(
                        parse_usage_from_output(
                            fix_res.stdout,
                            fix_res.stderr,
                            prompt_chars=len(fix_prompt),
                            stage="fix",
                            round_num=round_num,
                            model=round_coder_model or round_coder_adapter,
                            duration_s=fix_res.duration_s,
                        )
                    )
                    _write_log(
                        state_dir,
                        f"fix-round-{round_num}.log",
                        header=f"fix round {round_num} ({round_coder_adapter}:{round_coder_model or 'default'})",
                        res=fix_res,
                    )
                    if b_reason := _budget_reason(state, options, before_stage=False):
                        return _escalate_budget(state, state_dir, b_reason, resume_phase="fixing")
                    if fix_res.timed_out:
                        blocking.append(f"FIX_AGENT_TIMED_OUT: coding agent timed out after {options.timeout}s")
                    elif fix_res.exit_code != 0:
                        blocking.append(f"FIX_AGENT_FAILED: coding agent exited {fix_res.exit_code}: {_tail_exec(fix_res)}")
                    else:
                        attempt.coder_summary = _extract_coder_summary(fix_res.stdout, state.brief.title)

                # 4b. Deterministic Branch, Untrusted-Path (unfiltered!), Repro-Tamper, and Non-Empty Diff Guards
                if not blocking:
                    branch_violation = _verify_expected_branch(worktree, state.branch_name)
                    if branch_violation:
                        blocking.append(branch_violation)
                if not blocking:
                    try:
                        raw_changed = list_worktree_changed_paths(worktree, state.base_sha)
                        bad_paths = check_untrusted_sensitive_paths(
                            raw_changed,
                            trust=state.brief.trust,
                            protected_paths=protected_paths,
                        )
                        if bad_paths:
                            blocking.append(f"UNTRUSTED_SENSITIVE_PATH_MODIFIED: {', '.join(bad_paths)}")
                        tampered = check_repro_tamper(worktree, state.repro_files, allow_repro_edit=options.allow_repro_edit)
                        if tampered:
                            blocking.append(f"REPRO_TEST_MODIFIED_DURING_FIX: {'; '.join(tampered)}")
                        changed_paths = _filter_cache_paths(raw_changed)
                        non_repro = [p for p in changed_paths if p not in state.repro_files]
                        if not non_repro:
                            blocking.append("NO_PRODUCTION_DIFF: fix produced no changes outside locked reproduction files")
                        elif cfg.budget.require_prod_files and not any(classify_file(p) == "prod" for p in non_repro):
                            blocking.append("ZERO_PROD_FILES: fix did not modify any production file")
                    except GitError as exc:
                        blocking.append(f"GUARD_ERROR: {exc}")

                # 4c. Deterministic Repro Green Check
                if not blocking and state.repro_command:
                    try:
                        green_res = run_local_command(
                            state.repro_command,
                            worktree,
                            options.cmd_timeout,
                            strip_sensitive_env=strip_env,
                        )
                    except AgentError as exc:
                        blocking.append(f"REPRO_GREEN_ERROR: {exc}")
                    else:
                        _write_log(state_dir, f"repro-green-round-{round_num}.log", header=f"repro-green round {round_num}", res=green_res)
                        attempt.repro_exit_code = -1 if green_res.timed_out else green_res.exit_code
                        if green_res.timed_out:
                            blocking.append(f"REPRO_GREEN_TIMED_OUT: repro command timed out after {options.cmd_timeout}s")
                        elif green_res.exit_code != 0:
                            blocking.append(f"REPRO_STILL_FAILING (exit {green_res.exit_code}): {_tail_exec(green_res)}")

                # 4d. Deterministic Regression Test Check
                if not blocking and effective_test_cmd:
                    try:
                        test_res = run_local_command(
                            effective_test_cmd,
                            worktree,
                            options.cmd_timeout,
                            strip_sensitive_env=strip_env,
                        )
                    except AgentError as exc:
                        blocking.append(f"TEST_CMD_ERROR: {exc}")
                    else:
                        _write_log(state_dir, f"test-round-{round_num}.log", header=f"test round {round_num}", res=test_res)
                        attempt.test_exit_code = -1 if test_res.timed_out else test_res.exit_code
                        if test_res.timed_out:
                            blocking.append(f"TEST_CMD_TIMED_OUT: test command timed out after {options.cmd_timeout}s")
                        elif test_res.exit_code != 0:
                            blocking.append(f"TEST_CMD_FAILED (exit {test_res.exit_code}): {_tail_exec(test_res)}")

                # 4d-post. Re-run Security & Anti-Cheating Guards AFTER untrusted code ran in 4c/4d (before git add -A!)
                if not blocking:
                    branch_violation = _verify_expected_branch(worktree, state.branch_name)
                    if branch_violation:
                        blocking.append(branch_violation)
                if not blocking:
                    try:
                        post_exec_raw = list_worktree_changed_paths(worktree, state.base_sha)
                        post_bad = check_untrusted_sensitive_paths(
                            post_exec_raw,
                            trust=state.brief.trust,
                            protected_paths=protected_paths,
                        )
                        if post_bad:
                            blocking.append(f"UNTRUSTED_SENSITIVE_PATH_MODIFIED: {', '.join(post_bad)}")
                        post_tampered = check_repro_tamper(worktree, state.repro_files, allow_repro_edit=options.allow_repro_edit)
                        if post_tampered:
                            blocking.append(f"REPRO_TEST_MODIFIED_DURING_FIX: {'; '.join(post_tampered)}")
                        post_non_repro = [p for p in _filter_cache_paths(post_exec_raw) if p not in state.repro_files]
                        if not post_non_repro:
                            blocking.append("NO_PRODUCTION_DIFF: fix produced no changes outside locked reproduction files")
                    except GitError as exc:
                        blocking.append(f"GUARD_ERROR: {exc}")

                # 4e. Clean Round Commit + Committed-Tree Guard + Deterministic Mechanical Gate (`no-slop-pr check`)
                check_res = None
                committed_paths = []
                if not blocking:
                    commit_msg = _sanitize_commit_subject(state.brief.title)
                    try:
                        attempt.head_sha = commit_all_in_worktree(
                            worktree,
                            commit_msg,
                            base_sha=state.base_sha,
                            expected_branch=state.branch_name,
                        )
                        committed_paths = list_committed_changed_paths(worktree, state.base_sha, "HEAD")
                        committed_bad = check_untrusted_sensitive_paths(
                            committed_paths,
                            trust=state.brief.trust,
                            protected_paths=protected_paths,
                        )
                        if committed_bad:
                            blocking.append(f"UNTRUSTED_SENSITIVE_PATH_MODIFIED: {', '.join(committed_bad)}")
                        committed_tampered = check_repro_tamper(worktree, state.repro_files, allow_repro_edit=options.allow_repro_edit)
                        if committed_tampered:
                            blocking.append(f"REPRO_TEST_MODIFIED_DURING_FIX: {'; '.join(committed_tampered)}")
                        if not blocking:
                            check_res = run_check(
                                worktree,
                                _effective_check_config(cfg, state, worktree=worktree, review_lane=options.review_lane),
                                base_ref=state.base_sha,
                                head_ref="HEAD",
                                explicit_config=bool(options.config_path),
                                ai_used=True,
                                disclosure_blocking=False,
                            )
                            attempt.check_verdict = "PASS" if check_res.passed else "FAIL"
                            if not check_res.passed:
                                for f in check_res.errors:
                                    loc = f"{f.file}:{f.line}: " if f.file and f.line is not None else (f"{f.file}: " if f.file else "")
                                    blocking.append(f"CHECK_FAILED [{f.code}] {loc}{f.message}")
                    except (GitError, ConfigError) as exc:
                        msg = str(exc)
                        if "WORKTREE_BRANCH_CHANGED" in msg:
                            branch_violation = msg
                            blocking.append(msg)
                        else:
                            blocking.append(f"COMMIT_OR_CHECK_ERROR: {msg}")

            # 4f. Cross-Model Blind Review (`no-slop-pr review` + `verify` + optional Angle B strict maintainer gate)
            review_res: ReviewStageResult | None = None
            angle_b_res: AngleBStageResult | None = None
            effective_lane = "fast"
            effective_tier = "L1"
            lane_reason = "auto L1: localized diff"
            if not blocking and check_res is not None:
                effective_lane, effective_tier, lane_reason = resolve_review_lane(
                    options.review_lane,
                    prod_net=check_res.metrics.prod_net,
                    prod_added=check_res.metrics.prod_added,
                    prod_files=check_res.metrics.prod_files,
                    triage_tier=_resolve_run_tier(state),
                )
                attempt.review_lane_used = effective_lane
                state.review_lane_used = effective_lane
                if resuming_substage != "angle_a_passed":
                    state.review_angle_b_receipt_path = None
                state.pending_round = {
                    "round_num": round_num,
                    "substage": "angle_a_passed" if resuming_substage == "angle_a_passed" else "fix_committed",
                    "head_sha": attempt.head_sha,
                    "coder_model_used": attempt.coder_model_used,
                    "coder_summary": attempt.coder_summary,
                    "repro_exit_code": attempt.repro_exit_code,
                    "test_exit_code": attempt.test_exit_code,
                    "test_cmd": effective_test_cmd,
                    "repro_command": state.repro_command or None,
                    "check_verdict": attempt.check_verdict,
                    "review_receipt_path": state.review_receipt_path if resuming_substage == "angle_a_passed" else None,
                    "review_lane": effective_lane,
                    "effective_tier": effective_tier,
                    "lane_reason": lane_reason,
                }
                save_state(state_dir, state)
                _, fix_to_review_json = save_handoff(
                    state_dir,
                    f"fix-round-{round_num}-to-review",
                    StageHandoff(
                        from_stage="fix",
                        to_stage="review",
                        round_num=round_num,
                        target_files=committed_paths or _hydrated_files_list(state),
                        locked_repro_files=sorted(state.repro_files),
                        repro_cmd=state.repro_command or "",
                        repro_red_exit=state.repro_red_exit_code,
                        confirmed_facts=[
                            *(
                                [f"Repro transitioned Red({state.repro_red_exit_code}) -> Green({attempt.repro_exit_code})"]
                                if attempt.repro_exit_code is not None
                                else []
                            ),
                            *(
                                [f"Regression test exit={attempt.test_exit_code}"]
                                if attempt.test_exit_code is not None
                                else []
                            ),
                            f"Objective check={attempt.check_verdict or 'PASS'}",
                            f"Review lane={effective_lane} ({effective_tier}: {lane_reason})",
                        ],
                        invariants=[
                            "Locked repro files verified unchanged"
                            if not options.allow_repro_edit and state.repro_files
                            else "Clean single commit on isolated worktree"
                        ],
                        summary=attempt.coder_summary or state.brief.title,
                    ),
                )
                review_options = replace(
                    options,
                    coder_model=round_coder_model,
                    repro_files=tuple(sorted(state.repro_files)),
                    handoff_json=fix_to_review_json,
                )
                if resuming_substage == "angle_a_passed":
                    if isinstance(pending, dict) and isinstance(pending.get("review_receipt_path"), str):
                        state.review_receipt_path = pending["review_receipt_path"]
                    review_res = _load_verified_review_stage(
                        state,
                        review_options,
                        worktree=worktree,
                        cfg=cfg,
                        live_head=attempt.head_sha or "",
                        effective_issue_policy=effective_issue_policy,
                    )
                    attempt.review_verdict = review_res.verdict
                else:
                    if b_reason := _budget_reason(state, options, before_stage=True):
                        return _escalate_budget(state, state_dir, b_reason, resume_phase="fixing")
                    try:
                        review_res = runners.review_fn(
                            worktree, state.base_sha, "HEAD", state.brief, cfg, review_options, state_dir, round_num
                        )
                    except (AgentError, GitError) as exc:
                        if isinstance(exc, AgentError) and exc.usage is not None:
                            state.usage_ledger.append(exc.usage)
                            if b_reason := _budget_reason(state, options, before_stage=False):
                                return _escalate_budget(state, state_dir, b_reason, resume_phase="fixing")
                        blocking.append(f"REVIEW_ERROR: {exc}")
                    else:
                        if review_res.usage is not None:
                            state.usage_ledger.append(review_res.usage)
                        attempt.review_verdict = review_res.verdict
                        state.review_receipt_path = review_res.receipt_path
                        if review_res.verdict == "DROP":
                            drop_detail = review_res.summary or "Angle A reviewer returned DROP"
                            attempt.blocking_reasons = [f"REVIEW_DROP: {drop_detail}"]
                            state.pending_round = None
                            state.attempts.append(attempt)
                            return _drop_run(state, state_dir, options, f"REVIEW_DROP: {drop_detail}")
                        if not review_res.passed:
                            for item in review_res.findings:
                                blocking.append(f"REVIEW_FINDING [{item['file']}]: {item['reason']} -> {item['fix']}")
                            for verr in review_res.verify_errors:
                                blocking.append(f"VERIFY_FAILED: {verr}")
                            if not blocking:
                                blocking.append(f"REVIEW_{review_res.verdict}: {review_res.summary or 'review did not pass'}")
                        else:
                            state.pending_round = {
                                **state.pending_round,
                                "substage": "angle_a_passed",
                                "review_receipt_path": review_res.receipt_path,
                            }
                            save_state(state_dir, state)

                # Angle B strict maintainer 100-point audit (runs on dual lane only after Angle A passed)
                if not blocking and review_res is not None and effective_lane == "dual":
                    if b_reason := _budget_reason(state, options, before_stage=True):
                        return _escalate_budget(state, state_dir, b_reason, resume_phase="fixing")
                    if runners.angle_b_fn is None:
                        raise PipelineError("Dual review lane requires an Angle B runner, but none is configured")
                    try:
                        angle_b_res = runners.angle_b_fn(
                            worktree,
                            state.base_sha,
                            "HEAD",
                            state.brief,
                            cfg,
                            review_options,
                            state_dir,
                            round_num,
                            effective_tier,
                            lane_reason,
                        )
                    except (AgentError, GitError) as exc:
                        if isinstance(exc, AgentError) and exc.usage is not None:
                            state.usage_ledger.append(exc.usage)
                            if b_reason := _budget_reason(state, options, before_stage=False):
                                return _escalate_budget(state, state_dir, b_reason, resume_phase="fixing")
                        blocking.append(f"ANGLE_B_ERROR: {exc}")
                    else:
                        if angle_b_res.usage is not None:
                            state.usage_ledger.append(angle_b_res.usage)
                        attempt.review_angle_b_verdict = angle_b_res.verdict
                        attempt.review_angle_b_score = angle_b_res.score_total
                        attempt.review_angle_b_receipt_path = angle_b_res.receipt_path
                        state.review_angle_b_receipt_path = angle_b_res.receipt_path
                        if angle_b_res.dropped:
                            drop_detail = angle_b_res.summary or (
                                "; ".join(angle_b_res.vetoes)
                                if angle_b_res.vetoes
                                else "Angle B strict maintainer rejected premise"
                            )
                            attempt.blocking_reasons = [f"ANGLE_B_DROP: {drop_detail}"]
                            state.pending_round = None
                            state.attempts.append(attempt)
                            return _drop_run(state, state_dir, options, f"ANGLE_B_DROP: {drop_detail}")
                        if not angle_b_res.passed:
                            for veto in angle_b_res.vetoes:
                                blocking.append(f"ANGLE_B_VETO: {veto}")
                            for issue in angle_b_res.blocking_issues:
                                blocking.append(f"ANGLE_B_BLOCKING: {issue}")
                            for verr in angle_b_res.verify_errors:
                                blocking.append(f"ANGLE_B_VERIFY_FAILED: {verr}")
                            if not blocking:
                                blocking.append(
                                    f"ANGLE_B_{angle_b_res.verdict}: {angle_b_res.summary or 'Angle B review did not pass'}"
                                )

            state.pending_round = None
            attempt.blocking_reasons = blocking
            state.attempts.append(attempt)

            if branch_violation:
                return _fail_run(state, state_dir, branch_violation)

            if (
                not blocking
                and check_res is not None
                and review_res is not None
                and (effective_lane != "dual" or (angle_b_res is not None and angle_b_res.passed))
            ):
                overall_summary = _compose_overall_coder_summary(state.attempts, state.brief.title)
                state.coder_summary = overall_summary
                state.phase = "verified"
                state.last_completed_phase = "verified"
                save_state(state_dir, state)
                if b_reason := _budget_reason(state, options, before_stage=False):
                    return _escalate_budget(state, state_dir, b_reason, resume_phase="verified")
                return _finalize_completed_run(
                    state,
                    state_dir,
                    worktree,
                    options,
                    coder_summary=overall_summary,
                    check_res=check_res,
                    review_res=review_res,
                    last_attempt=attempt,
                    angle_b_res=angle_b_res,
                    effective_lane=effective_lane,
                    effective_tier=effective_tier,
                    cfg=cfg,
                )

            state.last_completed_phase = "fixing"
            save_state(state_dir, state)
            if b_reason := _budget_reason(state, options, before_stage=False):
                return _escalate_budget(state, state_dir, b_reason, resume_phase="fixing")
            if round_num == options.max_rounds:
                return _escalate_run(state, state_dir, options)

        raise PipelineError("Unexpected termination of bounded fix loop")
    except KeyboardInterrupt:
        state.stop_reason = "INTERRUPTED"
        try:
            save_state(state_dir, state)
        except PipelineError:
            pass
        raise
