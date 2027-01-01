"""Pre-code bug idea triage (`no-slop-pr triage`) — kill weak ideas before coding."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from no_slop_pr.agent_runner import (
    TRUST_NOTE,
    resolve_agent,
    run_readonly_agent,
    select_json_object,
    validate_issue_url,
    validate_string_list_fields,
)
from no_slop_pr.config import Config, ConfigError, load_config
from no_slop_pr.formatting import format_triage_human
from no_slop_pr.git_ops import GitError, detect_base_ref, get_current_branch, get_head_sha, get_repo_root, is_inside_repo
from no_slop_pr.models import AgentError, Finding, err, warn
from no_slop_pr.prompts import (
    MODE_FRAMING,
    TRIAGE_FEATURE_PROMPT,
    TRIAGE_GEMINI_INSTRUCTION,
    TRIAGE_PROMPT,
    TRIAGE_USER_BUG_PROMPT,
)
from no_slop_pr.verify import REACHABILITY_VALUES

TRIAGE_MODES = ("contributor", "maintainer")
TRIAGE_KINDS = ("self_found", "user_bug", "feature")
TRIAGE_VERDICTS = ("GO", "ISSUE_FIRST", "DROP")
COMPLEXITY_TIERS = ("L1", "L2", "L3")

TRIAGE_PROMPTS: dict[str, str] = {
    "self_found": TRIAGE_PROMPT,
    "user_bug": TRIAGE_USER_BUG_PROMPT,
    "feature": TRIAGE_FEATURE_PROMPT,
}

MAX_IDEA_CHARS = 20_000
MAX_GUIDE_FILE_CHARS = 3_000
MAX_TOTAL_GUIDE_CHARS = 8_000
MAX_TRIAGE_HYDRATED_BYTES = 8_000

_GUIDE_CANDIDATES: tuple[tuple[str, ...], ...] = (
    ("CONTRIBUTING.md", ".github/CONTRIBUTING.md"),
    ("AGENTS.md",),
    (".github/pull_request_template.md", ".github/PULL_REQUEST_TEMPLATE.md"),
)
_LIST_FIELDS = ("niche_preconditions", "risk_flags", "evidence_refs")
_REQUIRED_FIELDS = (
    "verdict",
    "reviewer_model",
    "summary",
    "caller_reachability",
    "complexity_tier",
    *_LIST_FIELDS,
    "minimal_fix_plan",
)


class TriageError(AgentError):
    """Raised when pre-code triage cannot produce a trustworthy verdict (exit 2)."""


def read_idea(idea: str | None, idea_file: str | None) -> str:
    """Resolve bug idea text from `--idea`, `--idea-file`, or piped stdin."""
    if idea is not None and idea_file is not None:
        raise TriageError("Pass either --idea or --idea-file, not both")
    if idea is not None:
        raw = idea
    elif idea_file is not None:
        try:
            with open(idea_file, "r", encoding="utf-8", errors="replace") as fh:
                raw = fh.read(MAX_IDEA_CHARS + 1)
        except OSError as exc:
            raise TriageError(f"Cannot read --idea-file {idea_file}: {exc}") from exc
    else:
        if sys.stdin is None or sys.stdin.isatty():
            raise TriageError("No bug idea provided; pass --idea <text>, --idea-file <path>, or pipe the idea on stdin")
        raw = sys.stdin.read(MAX_IDEA_CHARS + 1)
    if not raw.strip():
        raise TriageError("Bug idea is empty; pass a non-empty --idea, --idea-file, or piped stdin")
    if len(raw) > MAX_IDEA_CHARS:
        return f"{raw[:MAX_IDEA_CHARS]}\n[idea truncated at {MAX_IDEA_CHARS} chars]"
    return raw.strip()


def gather_repo_guidance(repo_root: str) -> list[tuple[str, str]]:
    """Read bounded snippets of repository guidance files strictly inside `repo_root`."""
    snippets: list[tuple[str, str]] = []
    remaining = MAX_TOTAL_GUIDE_CHARS
    for candidates in _GUIDE_CANDIDATES:
        if remaining <= 0:
            break
        for rel in candidates:
            full = os.path.join(repo_root, rel)
            if not os.path.isfile(full):
                continue
            if not is_inside_repo(repo_root, os.path.realpath(full)):
                continue
            cap = min(MAX_GUIDE_FILE_CHARS, remaining)
            try:
                with open(full, "r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read(cap + 1)
            except OSError:
                continue
            truncated = len(text) > cap
            body = text[:cap].rstrip()
            if truncated:
                body += f"\n[{rel} truncated at {cap} chars]"
            if body:
                snippets.append((rel, body))
                remaining -= len(text[:cap])
            break
    return snippets


def _bound_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    marker = f"\n[hydrated context truncated at {max_bytes} bytes]"
    budget = max(0, max_bytes - len(marker.encode("utf-8")))
    return raw[:budget].decode("utf-8", errors="ignore").rstrip() + marker


def _validate_kind(kind: str) -> None:
    if kind not in TRIAGE_KINDS:
        raise TriageError(f"Invalid --kind {kind!r}; expected one of: {', '.join(TRIAGE_KINDS)}")


def build_triage_prompt(
    repo_root: str,
    idea: str,
    *,
    mode: str = "contributor",
    issue_url: str | None = None,
    hydrated_context: str | None = None,
    kind: str = "self_found",
) -> str:
    if mode not in TRIAGE_MODES:
        raise TriageError(f"Invalid --mode {mode!r}; expected one of: {', '.join(TRIAGE_MODES)}")
    _validate_kind(kind)
    selected_prompt = TRIAGE_PROMPTS[kind]
    head_sha = get_head_sha(repo_root)
    branch = get_current_branch(repo_root)
    guidance = gather_repo_guidance(repo_root)
    if guidance:
        guide_block = "\n\n".join(f"--- {rel} ---\n{body}" for rel, body in guidance)
    else:
        guide_block = "(none found)"
    hydrated_section = ""
    if hydrated_context and hydrated_context.strip():
        bounded = _bound_utf8(hydrated_context.strip(), MAX_TRIAGE_HYDRATED_BYTES)
        hydrated_section = f"\n\n--- pre-hydrated repository context (deterministic, zero-LLM) ---\n{bounded}"
    return (
        f"{selected_prompt}\n{MODE_FRAMING[mode]}\n\n"
        f"=== BEGIN CANDIDATE ===\n"
        f"mode: {mode}\n"
        f"kind: {kind}\n"
        f"branch: {branch}\n"
        f"head_sha: {head_sha[:12]}\n"
        f"linked_issue: {issue_url or '(none provided)'}\n\n"
        f"--- repository guidance ---\n{guide_block}\n\n"
        f"--- candidate bug idea ---\n{idea}{hydrated_section}\n"
        f"=== END CANDIDATE ===\n"
    )


def parse_triage_output(text: str) -> dict[str, Any]:
    """Parse and strictly validate the triage JSON payload returned by an agent CLI."""
    data = select_json_object(text, _REQUIRED_FIELDS)
    if not isinstance(data["verdict"], str) or data["verdict"] not in TRIAGE_VERDICTS:
        raise TriageError(f"Agent verdict must be one of {', '.join(TRIAGE_VERDICTS)}, got {data['verdict']!r}")
    if not isinstance(data["caller_reachability"], str) or data["caller_reachability"] not in REACHABILITY_VALUES:
        raise TriageError(f"Agent caller_reachability must be one of {', '.join(REACHABILITY_VALUES)}, got {data['caller_reachability']!r}")
    if not isinstance(data["complexity_tier"], str) or data["complexity_tier"] not in COMPLEXITY_TIERS:
        raise TriageError(f"Agent complexity_tier must be one of {', '.join(COMPLEXITY_TIERS)}, got {data['complexity_tier']!r}")
    for key in ("reviewer_model", "summary"):
        if not isinstance(data[key], str) or not data[key].strip():
            raise TriageError(f"Agent JSON field {key!r} must be a non-empty string")
    if not isinstance(data["minimal_fix_plan"], str):
        raise TriageError("Agent JSON field 'minimal_fix_plan' must be a string")
    if data["verdict"] == "GO" and not data["minimal_fix_plan"].strip():
        raise TriageError("Agent JSON field 'minimal_fix_plan' must be non-empty when verdict is GO")
    validate_string_list_fields(data, _LIST_FIELDS)
    return {k: data[k] for k in _REQUIRED_FIELDS}


def evaluate_triage_policy(
    triage: dict[str, Any],
    cfg: Config,
    *,
    issue_url: str | None = None,
    kind: str = "self_found",
) -> tuple[bool, list[Finding]]:
    """Enforce code-level contradiction and policy guards on a parsed triage result."""
    _validate_kind(kind)
    findings: list[Finding] = []
    reach = triage["caller_reachability"]
    verdict = triage["verdict"]
    clean_niche = [x.strip() for x in triage["niche_preconditions"] if x.strip()]

    if reach == "unverified":
        warn(findings, "CALLER_REACHABILITY_UNVERIFIED", "Triage agent could not verify outermost-to-sink caller reachability on live HEAD")

    if verdict == "GO":
        if reach == "unreachable":
            err(findings, "UNREACHABLE_GO_CONTRADICTION", "verdict GO contradicts caller_reachability 'unreachable'")
        if kind == "feature":
            err(
                findings,
                "FEATURE_REQUIRES_ISSUE_FIRST",
                "kind 'feature' requires ISSUE_FIRST before coding; verdict GO is not allowed",
            )
        else:
            cap = cfg.verify.max_niche_preconditions_without_issue
            if kind == "self_found" and len(clean_niche) > cap and not issue_url:
                err(
                    findings,
                    "COLD_PATH_PRECONDITIONS",
                    f"{len(clean_niche)} niche preconditions exceed cap {cap} without a linked --issue-url",
                )
            if triage["complexity_tier"] == "L3":
                err(
                    findings,
                    "L3_REQUIRES_ISSUE_FIRST",
                    "complexity_tier L3 (>70 net prod lines or public contract change) requires ISSUE_FIRST before coding",
                )

    errors = [f for f in findings if f.severity == "error"]
    passed = verdict == "GO" and not errors
    return passed, findings


def _load_triage_config(repo_root: str, config_path: str | None, no_config: bool) -> Config:
    base_ref: str | None = None
    if not config_path and not no_config:
        try:
            base_ref = detect_base_ref(repo_root, None)
        except GitError:
            base_ref = None
    return load_config(repo_root, base_ref=base_ref, config_path=config_path, no_config=no_config)


def run_triage_command(args: argparse.Namespace) -> int:
    try:
        return _run_triage(args)
    except (ConfigError, GitError, AgentError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


def _run_triage(args: argparse.Namespace) -> int:
    if args.timeout <= 0:
        raise TriageError("--timeout must be a positive number of seconds")
    if args.issue_url is not None:
        validate_issue_url(args.issue_url)
    kind = getattr(args, "kind", "self_found")
    idea = read_idea(args.idea, args.idea_file)
    repo_root = get_repo_root(args.repo)
    head_sha = get_head_sha(repo_root)
    branch = get_current_branch(repo_root)
    prompt = build_triage_prompt(repo_root, idea, mode=args.mode, issue_url=args.issue_url, kind=kind)
    if args.print_prompt:
        sys.stdout.write(prompt)
        return 0

    cfg = _load_triage_config(repo_root, args.config, getattr(args, "no_config", False))
    adapter, argv = resolve_agent(args.agent, args.cmd, args.model, instruction=TRIAGE_GEMINI_INSTRUCTION)
    output = run_readonly_agent(adapter, argv, prompt, repo_root, args.timeout, operation="triage")

    triage = parse_triage_output(output)
    passed, findings = evaluate_triage_policy(triage, cfg, issue_url=args.issue_url, kind=kind)
    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings if f.severity == "warning"]

    if args.json:
        payload = {
            "triage": {**triage, "adapter": adapter, "mode": args.mode, "kind": kind},
            "passed": passed,
            "policy_blocked": triage["verdict"] == "GO" and bool(errors),
            "findings": [f.to_dict() for f in findings],
            "errors": [f.to_dict() for f in errors],
            "warnings": [f.to_dict() for f in warnings],
            "head_sha": head_sha,
            "branch": branch,
            "issue_url": args.issue_url,
            "trust_note": TRUST_NOTE,
        }
        print(json.dumps(payload, indent=2))
    else:
        print(format_triage_human(triage, mode=args.mode, adapter=adapter, findings=findings))
    return 0 if passed else 1
