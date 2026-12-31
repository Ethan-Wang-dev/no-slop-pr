"""Adversarial agent-CLI review (`no-slop-pr review`) -> verify-compatible receipt."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import replace
import datetime
import json
import os
import re
import sys
import tempfile
from typing import Any

from no_slop_pr.agent_runner import (
    TRUST_NOTE,
    recover_json_prefix,
    require_tmp_outside,
    resolve_agent,
    run_readonly_agent,
    select_json_object,
    validate_issue_url,
    validate_string_list_fields,
)
from no_slop_pr.checks import LOCKFILES, classify_file
from no_slop_pr.config import ConfigError, load_config
from no_slop_pr.formatting import format_review_human
from no_slop_pr.git_ops import (
    FileStat,
    GitError,
    detect_base_ref,
    diff_worktree_snapshots,
    get_checkout_roots,
    get_commit_messages,
    get_dirty_tracked_files,
    get_numstat,
    get_repo_root,
    get_unified_diff,
    is_inside_repo,
    resolve_commit_sha,
    resolve_head_ref,
    run_git,
    worktree_snapshot,
)
from no_slop_pr.models import AgentError
from no_slop_pr.pipeline.guards import ANGLE_B_MIN_SCORE_L1, ANGLE_B_MIN_SCORE_L2, VALID_ANGLE_B_VERDICTS
from no_slop_pr.pipeline.handoff import compose_cache_stable_prompt
from no_slop_pr.pipeline.repro_verify import ReproTerminated, ReproVerifyResult, run_repro_verify
from no_slop_pr.pipeline.review_context import SEMANTIC_RULE_IDS, build_base_context, build_semantic_review
from no_slop_pr.prompts import ANGLE_B_MAINTAINER_PROMPT, GEMINI_INSTRUCTION, REVIEW_PROMPT, SEMANTIC_REVIEW_BLOCK
from no_slop_pr.verify import REACHABILITY_VALUES, is_placeholder_model, verify_receipt

AUTHOR_MODEL_ERROR = (
    "--author-model is missing or a placeholder; pass --author-model <id> (the model that wrote the change) so the receipt can "
    "prove a distinct reviewer model, or --allow-unspecified-author to waive that check for this run"
)
WAIVER_NOTE = "--allow-unspecified-author: distinct reviewer-model check waived for this run; a later `no-slop-pr verify` of this receipt still fails MISSING_AUTHOR_MODEL"
VERDICT_TO_RECEIPT = {"SHIP": "SHIP", "FIX_FIRST": "FIX", "DROP": "DROP"}
MAX_FILE_DIFF_CHARS, MAX_TOTAL_DIFF_CHARS, MAX_PR_BODY_CHARS = 20_000, 80_000, 20_000
_LIST_FIELDS = ("niche_preconditions", "failure_mode_hits", "evidence_refs")
_REQUIRED_FIELDS = ("verdict", "reviewer_model", "summary", "caller_reachability", *_LIST_FIELDS, "findings")
_ANGLE_B_LIST_FIELDS = ("vetoes", "blocking_issues", "subtraction_suggestions")
_ANGLE_B_REQUIRED_FIELDS = ("verdict", "score_total", *_ANGLE_B_LIST_FIELDS, "summary")
_GITHUB_LOGIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}(?:\[bot\])?", re.ASCII)
_CLASS_ORDER = {"prod": 0, "test": 1, "doc": 2}  # anything else (meta: lockfiles, CI) last, so docs never evict tests
_DIFF_ARGS = ["diff", "-M", "--no-color", "--no-ext-diff"]


class ReviewError(AgentError):
    """Raised when the agent review cannot produce a trustworthy verdict (exit 2)."""


def read_pr_body(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read(MAX_PR_BODY_CHARS + 1)
    except OSError as exc:
        raise ReviewError(f"Cannot read --pr-body file {path}: {exc}") from exc
    return text if len(text) <= MAX_PR_BODY_CHARS else f"{text[:MAX_PR_BODY_CHARS]}\n[PR description truncated at {MAX_PR_BODY_CHARS} chars]"


def validate_issue_author(login: str) -> str:
    if not _GITHUB_LOGIN_RE.fullmatch(login):
        raise ReviewError(f"Invalid --issue-author {login!r}: expected a GitHub login (letters, digits, single hyphens, max 39 chars)")
    return login


def _omit_reason(st: FileStat) -> str | None:
    base = os.path.basename(st.path).lower()
    return "lockfile" if base in LOCKFILES else "binary" if st.is_binary else "svg" if base.endswith(".svg") else None


def _file_diff(repo_root: str, base_ref: str, head_sha: str, st: FileStat) -> str:
    paths = [f":(literal){p}" for p in (st.old_path, st.path) if p]  # literal pathspecs: names with spaces, globs, renames
    rc, out, err = run_git(repo_root, [*_DIFF_ARGS, f"{base_ref}...{head_sha}", "--", *paths])
    if rc != 0:
        raise GitError(f"git diff failed for {st.path}: {err.strip()}")
    return out.rstrip()


def _diff_section(repo_root: str, base_ref: str, head_sha: str) -> tuple[list[str], str]:
    """Per-file diffs (prod, test, doc, then other files) with lockfiles/binaries/SVGs/huge files omitted and a total cap; every file stays listed."""
    stats = sorted(get_numstat(repo_root, base_ref, head_sha), key=lambda st: _CLASS_ORDER.get(classify_file(st.path), 3))
    files, chunks, omitted, used = [], [], [], 0
    for st in stats:
        min_len = (st.added or 0) + (st.deleted or 0)  # a diff is at least one char per changed line: skip hopeless fetches
        reason = _omit_reason(st) or ("too large" if min_len > MAX_FILE_DIFF_CHARS else "total diff cap" if used + min_len > MAX_TOTAL_DIFF_CHARS else None)
        if reason is None:
            body = _file_diff(repo_root, base_ref, head_sha, st)
            if len(body) > MAX_FILE_DIFF_CHARS:
                reason = "too large"
            elif used + len(body) > MAX_TOTAL_DIFF_CHARS:
                reason = "total diff cap"
            else:
                chunks.append(body)
                used += len(body) + 1
        files.append(
            f"- {st.old_path + ' -> ' if st.old_path else ''}{st.path} " + ("(binary)" if st.is_binary else f"(+{st.added}/-{st.deleted})")
            + (f" (diff omitted: {reason}; read it from disk)" if reason else "")
        )
        if reason:
            omitted.append(f"{st.path} ({reason})")
    if not files:
        return [], ""
    diff = "\n".join(chunks) or "(no inline diff)"
    if omitted:
        cap = f"; total diff cap of {MAX_TOTAL_DIFF_CHARS} chars reached" if any(o.endswith("(total diff cap)") for o in omitted) else ""
        diff += f"\n[diff omitted for {len(omitted)} file(s){cap}; read them from disk: {', '.join(omitted)}]"
    return files, diff


def build_prompt(
    repo_root: str,
    base_ref: str,
    head_label: str,
    head_sha: str,
    *,
    pr_body: str | None = None,
    issue_url: str | None = None,
    handoff_json: str | None = None,
    semantic: bool = False,
    base_context: str = "",
) -> str:
    """Build the cache-stable review prompt; `semantic` extends the static prefix, `base_context` the dynamic tail."""
    files, diff = _diff_section(repo_root, base_ref, head_sha)
    if not files:
        raise ReviewError(f"No changes between {base_ref} and {head_label}; nothing to review")
    commits = [f"--- commit {sha[:12]} ---\n{msg or '(empty message)'}" for sha, msg in get_commit_messages(repo_root, base_ref, head_sha)]
    handoff_block = (
        f"\n\n--- stage handoff (JSON) ---\n{handoff_json.strip()}"
        if handoff_json and handoff_json.strip()
        else ""
    )
    base_context_block = f"\n\n{base_context.strip()}" if base_context.strip() else ""
    dynamic_tail = (
        f"=== BEGIN CHANGE ===\nbase_ref: {base_ref}\nhead_ref: {head_label} ({head_sha})\n"
        f"linked_issue: {issue_url or '(none provided)'}\nchanged_files:\n" + "\n".join(files)
        + "\n\ncommit_messages (full):\n" + ("\n".join(commits) or "(none)")
        + "\n\n--- PR description ---\n" + ((pr_body or "").strip() or "(none provided)")
        + handoff_block
        + base_context_block
        + f"\n\n--- unified diff ({base_ref}...{head_sha}) ---\n{diff}\n=== END CHANGE ===\n"
    )
    static_prefix = REVIEW_PROMPT + "\n" + SEMANTIC_REVIEW_BLOCK if semantic else REVIEW_PROMPT
    return compose_cache_stable_prompt(static_prefix, dynamic_tail)


def build_angle_b_prompt(
    repo_root: str,
    base_ref: str,
    head_label: str,
    head_sha: str,
    *,
    pr_body: str | None = None,
    issue_url: str | None = None,
    handoff_json: str | None = None,
    effective_tier: str = "L2",
    lane_reason: str = "",
) -> str:
    """Build a cache-stable Angle B strict-maintainer prompt (static prefix first, dynamic diff/handoff tail)."""
    files, diff = _diff_section(repo_root, base_ref, head_sha)
    if not files:
        raise ReviewError(f"No changes between {base_ref} and {head_label}; nothing to review")
    commits = [
        f"--- commit {sha[:12]} ---\n{msg or '(empty message)'}"
        for sha, msg in get_commit_messages(repo_root, base_ref, head_sha)
    ]
    min_score = ANGLE_B_MIN_SCORE_L2 if effective_tier == "L2" else ANGLE_B_MIN_SCORE_L1
    handoff_block = (
        f"\n\n--- stage handoff (JSON) ---\n{handoff_json.strip()}"
        if handoff_json and handoff_json.strip()
        else ""
    )
    dynamic_tail = (
        f"=== BEGIN CHANGE ===\n"
        f"review_tier: {effective_tier} (required_min_score={min_score}/100"
        + (f"; routing_reason={lane_reason}" if lane_reason else "")
        + ")\n"
        f"base_ref: {base_ref}\nhead_ref: {head_label} ({head_sha})\n"
        f"linked_issue: {issue_url or '(none provided)'}\nchanged_files:\n" + "\n".join(files)
        + "\n\ncommit_messages (full):\n" + ("\n".join(commits) or "(none)")
        + "\n\n--- PR description ---\n" + ((pr_body or "").strip() or "(none provided)")
        + handoff_block
        + f"\n\n--- unified diff ({base_ref}...{head_sha}) ---\n{diff}\n=== END CHANGE ===\n"
    )
    return compose_cache_stable_prompt(ANGLE_B_MAINTAINER_PROMPT, dynamic_tail)


def parse_angle_b_output(text: str) -> dict[str, Any]:
    """Parse and validate strict Angle B JSON verdict output."""
    data = select_json_object(text, _ANGLE_B_REQUIRED_FIELDS)
    verdict = data["verdict"]
    if not isinstance(verdict, str) or verdict not in VALID_ANGLE_B_VERDICTS:
        raise ReviewError(
            f"Angle B verdict must be one of {', '.join(VALID_ANGLE_B_VERDICTS)}, got {verdict!r}"
        )
    score = data["score_total"]
    if isinstance(score, bool) or not isinstance(score, int) or score < 0 or score > 100:
        raise ReviewError(f"Angle B score_total must be an integer 0..100, got {score!r}")
    validate_string_list_fields(data, _ANGLE_B_LIST_FIELDS)
    if not isinstance(data["summary"], str):
        raise ReviewError("Angle B JSON field 'summary' must be a string")
    reviewer_model = data.get("reviewer_model")
    if reviewer_model is not None and not isinstance(reviewer_model, str):
        raise ReviewError("Angle B JSON field 'reviewer_model' must be a string when present")
    clean: dict[str, Any] = {
        "verdict": verdict,
        "score_total": score,
        "vetoes": list(data["vetoes"]),
        "blocking_issues": list(data["blocking_issues"]),
        "subtraction_suggestions": list(data["subtraction_suggestions"]),
        "summary": data["summary"],
    }
    if isinstance(reviewer_model, str) and reviewer_model.strip():
        clean["reviewer_model"] = reviewer_model.strip()
    return clean


def build_angle_b_receipt(
    angle_b: dict[str, Any],
    *,
    head_sha: str,
    base_ref: str,
    adapter: str,
    author_model: str | None,
    reviewer_model: str | None,
    effective_tier: str,
    lane_reason: str = "",
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Build a persisted Angle B receipt bound to live `head_sha` and round `author_model`."""
    ts = (now or datetime.datetime.now(datetime.timezone.utc)).replace(microsecond=0)
    resolved_reviewer = (
        str(angle_b.get("reviewer_model") or "").strip()
        or (reviewer_model or "").strip()
        or "unspecified"
    )
    return {
        "head_sha": head_sha,
        "base_ref": base_ref,
        "verdict": angle_b["verdict"],
        "score_total": angle_b["score_total"],
        "vetoes": list(angle_b["vetoes"]),
        "blocking_issues": list(angle_b["blocking_issues"]),
        "subtraction_suggestions": list(angle_b["subtraction_suggestions"]),
        "summary": angle_b["summary"],
        "author_model": (author_model or "").strip() or "unspecified",
        "reviewer_model": resolved_reviewer,
        "adapter": adapter,
        "effective_tier": effective_tier,
        "lane_reason": lane_reason,
        "review_angle": "B",
        "checked_at": ts.isoformat().replace("+00:00", "Z"),
    }


_REV_RULE_RE = re.compile(r"^\W*REV[-_ ](MECHANISM|LAYER|ROOT[-_ ]CAUSE)\b", re.IGNORECASE)
_PATH_TAIL_RE = re.compile(r"[-./\\]\w")
_REV_ID_KEYS = ("rule_id", "id", "rule", "code", "file", "reason", "claim")


def _canonical_rev_rule(value: Any, *, is_path: bool = False) -> str | None:
    match = _REV_RULE_RE.match(value) if isinstance(value, str) else None
    if match is None or (is_path and _PATH_TAIL_RE.match(value, match.end())):
        return None
    rule_id = "REV-" + re.sub(r"[_ ]", "-", match.group(1)).upper()
    return rule_id if rule_id in SEMANTIC_RULE_IDS else None


def _misplaced_semantic_rule(item: Any) -> str | None:
    """Return the canonical `REV-*` rule that identifies a legacy findings entry, if any."""
    if isinstance(item, str):
        return _canonical_rev_rule(item)
    if not isinstance(item, dict):
        return None
    for key in _REV_ID_KEYS:
        if (rule_id := _canonical_rev_rule(item.get(key), is_path=key == "file")) is not None:
            return rule_id
    return None


def _select_review_object(text: str) -> tuple[dict[str, Any], bool]:
    """Return `(review object, semantic_items tail dropped)`; fail closed on conflicting objects."""
    recovered = recover_json_prefix(text, _REQUIRED_FIELDS, "semantic_items")
    try:
        selected = select_json_object(text, _REQUIRED_FIELDS)
    except AgentError:
        if recovered is None:
            raise
        return recovered, True
    if recovered is not None:
        raise AgentError("Agent output contains conflicting review objects")
    return selected, False


def parse_agent_output_with_semantic(text: str) -> tuple[dict[str, Any], Any, bool, list[dict[str, Any]]]:
    """Return `(legacy review, raw semantic_items, key present, misplaced/tail errors)`.

    `semantic_items` is carried through unvalidated, so a bad value or syntax error in the
    trailing `semantic_items` payload never raises. `REV-*` entries in `findings` are dropped
    from the legacy review and reported as misplaced.
    """
    data, tail_dropped = _select_review_object(text)
    if not isinstance(data["verdict"], str) or data["verdict"] not in VERDICT_TO_RECEIPT:
        raise ReviewError(f"Agent verdict must be one of {', '.join(VERDICT_TO_RECEIPT)}, got {data['verdict']!r}")
    if not isinstance(data["caller_reachability"], str) or data["caller_reachability"] not in REACHABILITY_VALUES:
        raise ReviewError(f"Agent caller_reachability must be one of {', '.join(REACHABILITY_VALUES)}, got {data['caller_reachability']!r}")
    for key in ("reviewer_model", "summary"):
        if not isinstance(data[key], str) or (key == "reviewer_model" and not data[key].strip()):
            raise ReviewError(f"Agent JSON field {key!r} must be a {'non-empty ' if key == 'reviewer_model' else ''}string")
    validate_string_list_fields(data, _LIST_FIELDS)
    if not isinstance(data["findings"], list):
        raise ReviewError("Agent JSON field 'findings' must be a list")
    findings: list[dict[str, str]] = []
    misplaced_errors: list[dict[str, Any]] = []
    for idx, item in enumerate(data["findings"]):
        if (rule_id := _misplaced_semantic_rule(item)) is not None:
            misplaced_errors.append({"index": idx, "rule_id": rule_id, "error": "misplaced_item"})
            continue
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ("file", "reason", "fix")):
            raise ReviewError(f"Agent JSON findings[{idx}] must be an object with string file, reason, fix")
        findings.append({k: item[k] for k in ("file", "reason", "fix")})
    clean = {k: data[k] for k in _REQUIRED_FIELDS}
    clean["findings"] = findings
    if tail_dropped:
        misplaced_errors.append({"index": None, "rule_id": None, "error": "semantic_items_json_error"})
        return clean, None, True, misplaced_errors
    return clean, data.get("semantic_items"), "semantic_items" in data, misplaced_errors


def parse_agent_output(text: str) -> dict[str, Any]:
    """Try whole stdout, ```json blocks (last first), then first '{' .. last '}'; prefer a complete verdict object."""
    return parse_agent_output_with_semantic(text)[0]


def build_receipt(
    review: dict[str, Any], *, head_sha: str, adapter: str, author_model: str | None,
    issue_url: str | None = None, issue_author: str | None = None, now: datetime.datetime | None = None,
) -> dict[str, Any]:
    ts = (now or datetime.datetime.now(datetime.timezone.utc)).replace(microsecond=0)
    issue = {"existing_issue_url": issue_url, "repo": validate_issue_url(issue_url), "existing_issue_author": issue_author or ""} if issue_url else {}
    return {
        "head_sha": head_sha,
        "verdict": VERDICT_TO_RECEIPT[review["verdict"]],
        "author_model": (author_model or "").strip() or "unspecified",
        "reviewer_model": review["reviewer_model"],
        "checked_at": ts.isoformat().replace("+00:00", "Z"),
        "niche_preconditions": review["niche_preconditions"],
        "evidence_refs": review["evidence_refs"],
        "review_source": "cli",
        "adapter": adapter,
        "summary": review["summary"],
        "caller_reachability": review["caller_reachability"],
        "failure_mode_hits": review["failure_mode_hits"],
        "findings": review["findings"],
        **issue,
    }


def _check_out_path(repo_root: str, out: str | None) -> str | None:
    """Validate the receipt destination before the agent runs; `None` means a new file in the system temp dir."""
    if out is None:
        require_tmp_outside(repo_root, "pass --out with a path outside the repo")
        return None
    path = os.path.realpath(out)
    if is_inside_repo(repo_root, path):
        raise ReviewError(f"--out must be outside the repository worktree: {out}")
    if not os.path.isdir(os.path.dirname(path)):
        raise ReviewError(f"--out parent directory does not exist: {os.path.dirname(path)}")
    return path


def write_receipt(receipt: dict[str, Any], out_path: str | None) -> str:
    """Write to `out_path`, or to a fresh file in the system temp dir (outside any worktree)."""
    try:
        if out_path is None:
            fd, out_path = tempfile.mkstemp(prefix="no-slop-pr-review-", suffix=".json")
            fh = os.fdopen(fd, "w", encoding="utf-8")
        else:
            fh = open(out_path, "w", encoding="utf-8")
        with fh:
            fh.write(json.dumps(receipt, indent=2) + "\n")
    except OSError as exc:
        raise ReviewError(f"Cannot write receipt to {out_path}: {exc}") from exc
    return out_path


def run_review_command(args: argparse.Namespace) -> int:
    try:
        return _run_review(args)
    except ReproTerminated as exc:
        with suppress(OSError):
            print(f"Terminated ({exc}).", file=sys.stderr)
        return 128 + exc.signum
    except (ConfigError, GitError, AgentError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


def _has_ancestor(path: str, root: str) -> bool:
    """Return whether `path` is at or below `root`, compared by file identity."""
    current = os.path.abspath(path)
    while True:
        with suppress(OSError):
            if os.path.samefile(current, root):
                return True
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent


def _reject_in_repo_config(repo_root: str, config_path: str) -> None:
    """Refuse a `--config` path inside any checkout or git dir of the repository under `--verify-repro`."""
    parent_dir = os.path.dirname(config_path) or "."
    parent_real = os.path.join(os.path.realpath(parent_dir), os.path.basename(config_path))
    candidates = (os.path.abspath(config_path), os.path.realpath(config_path), parent_real)
    raw_roots = [repo_root, *get_checkout_roots(repo_root)]
    roots = list(dict.fromkeys([*raw_roots, *(os.path.realpath(r) for r in raw_roots)]))
    if any(is_inside_repo(root, path) or _has_ancestor(path, root) for root in roots for path in candidates):
        raise ConfigError(
            f"--config {config_path!r} resolves inside the repository under review; "
            "with --verify-repro it must reside outside the checkout"
        )


def _collect_base_context(repo_root: str, base_ref: str, head_sha: str, problem_statement: str) -> tuple[str, dict[str, Any]]:
    """Collect advisory base context; any failure degrades to an empty block instead of blocking the review."""
    try:
        diff_text = get_unified_diff(repo_root, base_ref, head_sha)
        return build_base_context(repo_root, base_ref, diff_text, problem_statement=problem_statement)
    except Exception:  # advisory only: must never affect the legacy review
        return "", {
            "contract_version": "rev-1",
            "problem_statement": problem_statement,
            "identifiers_searched": 0,
            "hits_included": 0,
            "chars_included": 0,
            "truncated": False,
            "redactions": 0,
            "degraded": ["base_context_error"],
        }


def _collect_semantic_review(
    repo_root: str,
    base_ref: str,
    head_sha: str,
    raw_semantic: Any,
    *,
    has_semantic: bool,
    context_stats: dict[str, Any],
    misplaced_errors: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Build the advisory result; any failure degrades to an empty result with every key present."""
    try:
        return build_semantic_review(
            repo_root, base_ref, head_sha, raw_semantic,
            has_key=has_semantic, context_stats=context_stats, misplaced_errors=misplaced_errors,
        )
    except Exception:  # advisory only: the verdict and exit code are already final
        return {
            "verified": [],
            "unverified": [],
            "clear": [],
            "insufficient_context": [],
            "parse_errors": [],
            "context_stats": {
                **context_stats,
                "citations_total": 0,
                "citations_grounded": 0,
                "citation_grounding_rate": None,
                "degraded": [*context_stats.get("degraded", []), "internal_error"],
            },
            "advisory_warnings": [],
        }


def _run_review(args: argparse.Namespace) -> int:
    if args.verify_repro and not args.allow_untrusted_exec:
        raise ReviewError(
            "--verify-repro executes PR branch code in worktrees sharing .git (not a sandbox); "
            "pass --allow-untrusted-exec to acknowledge and proceed"
        )
    if args.timeout <= 0:
        raise ReviewError("--timeout must be a positive number of seconds")
    if args.issue_url is not None:
        validate_issue_url(args.issue_url)
    if args.issue_author is not None:
        if args.issue_url is None:
            raise ReviewError("--issue-author requires --issue-url")
        validate_issue_author(args.issue_author)
    issue_url = args.issue_url
    pr_body = read_pr_body(args.pr_body) if args.pr_body is not None else None
    repo_root = get_repo_root(args.repo)
    if args.verify_repro and args.config:
        _reject_in_repo_config(repo_root, args.config)
    base_ref = detect_base_ref(repo_root, args.base)
    base_sha = resolve_commit_sha(repo_root, base_ref)  # pinned so branch moves mid-review cannot drift grounding
    head_sha, head_label = resolve_head_ref(repo_root, args.head)
    live_head = args.head.strip() == "HEAD"
    if live_head and (dirty := get_dirty_tracked_files(repo_root)):
        raise ReviewError(f"Commit or clean dirty tracked files before review: {', '.join(dirty[:4])}")
    # Commit messages do not count: they describe the change, not the observed failure.
    problem_statement = "present" if (pr_body and pr_body.strip()) else "absent"
    base_context_text, base_context_stats = _collect_base_context(repo_root, base_sha, head_sha, problem_statement)
    prompt = build_prompt(
        repo_root, base_ref, head_label, head_sha, pr_body=pr_body, issue_url=issue_url,
        semantic=True, base_context=base_context_text,
    )
    if args.print_prompt:
        sys.stdout.write(prompt)
        return 0

    cfg = load_config(repo_root, base_ref=base_ref, config_path=args.config, profile_override=args.profile, no_config=args.no_config)
    author_given = not is_placeholder_model(args.author_model or "")  # "", "unspecified", "n/a", ... count as missing
    waived = args.allow_unspecified_author and not author_given
    if waived:
        cfg = replace(cfg, verify=replace(cfg.verify, require_distinct_reviewer_model=False))
    elif not author_given and cfg.verify.require_distinct_reviewer_model:
        raise ReviewError(AUTHOR_MODEL_ERROR)  # fail before spending an agent run on a receipt that cannot pass
    notes = [WAIVER_NOTE] if waived else []
    adapter, argv = resolve_agent(args.agent, args.cmd, args.model, args.author_model, instruction=GEMINI_INSTRUCTION)
    out_path = _check_out_path(repo_root, args.out)
    repro_res: ReproVerifyResult | None = None
    if args.verify_repro:
        before_repro = worktree_snapshot(repo_root)
        repro_res = run_repro_verify(
            repo_root,
            base_ref,
            head_sha,
            cfg.repro_verify,
            kind=args.kind,
            workdir=args.repro_workdir,
            overrides={
                "setup_cmd": args.repro_setup_cmd,
                "build_cmd": args.repro_build_cmd,
                "test_cmd": args.repro_test_cmd,
                "junit_path": args.repro_junit_path,
            },
            stderr_stream=sys.stderr,
        )
        after_repro = worktree_snapshot(repo_root)
        if changed := diff_worktree_snapshots(before_repro, after_repro):
            raise ReviewError(
                f"Reverse verification modified or created files in the repository worktree: {', '.join(changed[:4])}"
            )
    output = run_readonly_agent(adapter, argv, prompt, repo_root, args.timeout, operation="review")
    review, raw_semantic, has_semantic, misplaced_errors = parse_agent_output_with_semantic(output)
    receipt_path = write_receipt(build_receipt(
        review, head_sha=head_sha, adapter=adapter, author_model=args.author_model, issue_url=issue_url, issue_author=args.issue_author,
    ), out_path)

    ai_used = None if args.ai_used is None else args.ai_used == "yes"
    res = verify_receipt(
        repo_root, receipt_path, cfg, base_ref=base_ref, head_ref=args.head,
        skip_check=args.skip_check, explicit_config=bool(args.config),
        ai_used=ai_used, pr_body_path=args.pr_body,
    )
    if repro_res is not None:
        res.findings.extend(repro_res.to_findings(kind=args.kind))
        res.repro_verify = repro_res.to_dict()
    passed = review["verdict"] == "SHIP" and res.passed
    exit_code = 0 if passed else 1

    # Advisory from here on: the verdict, `passed`, and the exit code are already final.
    semantic_review = _collect_semantic_review(
        repo_root, base_sha, head_sha, raw_semantic,
        has_semantic=has_semantic, context_stats=base_context_stats, misplaced_errors=misplaced_errors,
    )
    if args.json:
        payload = {
            "review": {**review, "adapter": adapter},
            "receipt_path": receipt_path,
            "verify": res.to_dict(),
            "ai_policy": res.ai_policy,
            "repro_verify": res.repro_verify,
            "passed": passed,
            "notes": notes,
            "trust_note": TRUST_NOTE,
            "semantic_review": semantic_review,
        }
        print(json.dumps(payload, indent=2))
    else:
        print(format_review_human(review, adapter, receipt_path, notes, res, semantic_review=semantic_review))
    return exit_code
