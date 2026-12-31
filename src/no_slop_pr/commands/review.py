"""Adversarial agent-CLI review (`no-slop-pr review`) -> verify-compatible receipt."""

from __future__ import annotations

import argparse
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
    get_commit_messages,
    get_dirty_tracked_files,
    get_numstat,
    get_repo_root,
    is_inside_repo,
    resolve_head_ref,
    run_git,
)
from no_slop_pr.models import AgentError
from no_slop_pr.pipeline.handoff import compose_cache_stable_prompt
from no_slop_pr.prompts import GEMINI_INSTRUCTION, REVIEW_PROMPT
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
) -> str:
    files, diff = _diff_section(repo_root, base_ref, head_sha)
    if not files:
        raise ReviewError(f"No changes between {base_ref} and {head_label}; nothing to review")
    commits = [f"--- commit {sha[:12]} ---\n{msg or '(empty message)'}" for sha, msg in get_commit_messages(repo_root, base_ref, head_sha)]
    handoff_block = (
        f"\n\n--- stage handoff (JSON) ---\n{handoff_json.strip()}"
        if handoff_json and handoff_json.strip()
        else ""
    )
    dynamic_tail = (
        f"=== BEGIN CHANGE ===\nbase_ref: {base_ref}\nhead_ref: {head_label} ({head_sha})\n"
        f"linked_issue: {issue_url or '(none provided)'}\nchanged_files:\n" + "\n".join(files)
        + "\n\ncommit_messages (full):\n" + ("\n".join(commits) or "(none)")
        + "\n\n--- PR description ---\n" + ((pr_body or "").strip() or "(none provided)")
        + handoff_block
        + f"\n\n--- unified diff ({base_ref}...{head_sha}) ---\n{diff}\n=== END CHANGE ===\n"
    )
    return compose_cache_stable_prompt(REVIEW_PROMPT, dynamic_tail)


def parse_agent_output(text: str) -> dict[str, Any]:
    """Try whole stdout, ```json blocks (last first), then first '{' .. last '}'; prefer a complete verdict object."""
    data = select_json_object(text, _REQUIRED_FIELDS)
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
    for idx, item in enumerate(data["findings"]):
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ("file", "reason", "fix")):
            raise ReviewError(f"Agent JSON findings[{idx}] must be an object with string file, reason, fix")
    clean = {k: data[k] for k in _REQUIRED_FIELDS}
    clean["findings"] = [{k: f[k] for k in ("file", "reason", "fix")} for f in data["findings"]]
    return clean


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
    except (ConfigError, GitError, AgentError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


def _run_review(args: argparse.Namespace) -> int:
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
    base_ref = detect_base_ref(repo_root, args.base)
    head_sha, head_label = resolve_head_ref(repo_root, args.head)
    live_head = args.head.strip() == "HEAD"
    if live_head and (dirty := get_dirty_tracked_files(repo_root)):
        raise ReviewError(f"Commit or clean dirty tracked files before review: {', '.join(dirty[:4])}")
    prompt = build_prompt(repo_root, base_ref, head_label, head_sha, pr_body=pr_body, issue_url=issue_url)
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
    output = run_readonly_agent(adapter, argv, prompt, repo_root, args.timeout, operation="review")
    review = parse_agent_output(output)
    receipt_path = write_receipt(build_receipt(
        review, head_sha=head_sha, adapter=adapter, author_model=args.author_model, issue_url=issue_url, issue_author=args.issue_author,
    ), out_path)

    res = verify_receipt(
        repo_root, receipt_path, cfg, base_ref=base_ref, head_ref=args.head,
        skip_check=args.skip_check, explicit_config=bool(args.config),
    )
    passed = review["verdict"] == "SHIP" and res.passed
    if args.json:
        payload = {"review": {**review, "adapter": adapter}, "receipt_path": receipt_path, "verify": res.to_dict(), "passed": passed, "notes": notes, "trust_note": TRUST_NOTE}
        print(json.dumps(payload, indent=2))
    else:
        print(format_review_human(review, adapter, receipt_path, notes, res))
    return 0 if passed else 1
