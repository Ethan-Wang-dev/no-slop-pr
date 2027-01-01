"""CLI handlers for deterministic gate subcommands (`no-slop-pr check` and `verify`)."""

from __future__ import annotations

import argparse
from contextlib import suppress
import json
import os
import sys

from no_slop_pr.checks import run_check
from no_slop_pr.config import ConfigError, apply_tier_budget, load_config
from no_slop_pr.formatting import format_result_human
from no_slop_pr.git_ops import GitError, detect_base_ref, get_repo_root
from no_slop_pr.models import CheckResult, VerifyResult
from no_slop_pr.pipeline.repro_verify import ReproTerminated, run_repro_verify
from no_slop_pr.verify import add_unchecked_warnings, receipt_template, verify_receipt


def _validate_drafts(draft_paths: list[str], label: str = "Draft") -> None:
    for dp in draft_paths:
        if not os.path.isfile(dp):
            raise ConfigError(f"{label} file not found: {dp}")
        if not os.access(dp, os.R_OK):
            raise ConfigError(f"{label} file is not readable: {dp}")


def _with_pr_body(draft_paths: list[str], pr_body_path: str | None) -> list[str]:
    """Append the PR body to the scanned drafts unless it is already one of them."""
    if pr_body_path is None or os.path.realpath(pr_body_path) in {
        os.path.realpath(dp) for dp in draft_paths
    }:
        return draft_paths
    return [*draft_paths, pr_body_path]


def _parse_ai_used(val: str | None) -> bool | None:
    return {"yes": True, "no": False}.get(val) if val is not None else None


def _run_gate(args: argparse.Namespace) -> int:
    if args.command == "verify" and args.template:
        print(json.dumps(receipt_template(), indent=2))
        return 0
    if args.command == "verify" and not args.receipt:
        print("Error: --receipt <path> is required (or pass --template)", file=sys.stderr)
        return 2

    pr_body = getattr(args, "pr_body_file", None)
    _validate_drafts(args.draft)
    if pr_body is not None:
        _validate_drafts([pr_body], "PR body")
    drafts = _with_pr_body(args.draft, pr_body)
    repo_root = get_repo_root(args.repo)
    base_ref = detect_base_ref(repo_root, args.base)
    cfg = load_config(repo_root, base_ref=base_ref, config_path=args.config, profile_override=args.profile, no_config=args.no_config)
    if args.command == "check" and getattr(args, "tier", None):
        cfg = apply_tier_budget(cfg, args.tier)
    explicit_cfg = bool(args.config)
    common = dict(base_ref=base_ref, draft_paths=drafts, fake_timers=args.fake_timers, allow_dirty=args.allow_dirty, explicit_config=explicit_cfg)

    ai_used = _parse_ai_used(getattr(args, "ai_used", None))
    res: CheckResult | VerifyResult = (
        run_check(
            repo_root,
            cfg,
            head_ref=args.head,
            ai_used=ai_used,
            pr_body_path=args.pr_body_file,
            budget_exempt=args.budget_exempt,
            **common,
        )
        if args.command == "check"
        else verify_receipt(
            repo_root,
            args.receipt,
            cfg,
            pr_author=args.author,
            skip_check=args.skip_check,
            ai_used=ai_used,
            pr_body_path=args.pr_body_file,
            **common,
        )
    )
    if args.command in ("check", "verify") and args.verify_repro:
        repro_res = run_repro_verify(
            repo_root,
            base_ref,
            getattr(args, "head", None) or "HEAD",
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
        res.findings.extend(repro_res.to_findings(kind=args.kind))
        res.repro_verify = repro_res.to_dict()
    if args.command == "verify":
        add_unchecked_warnings(
            res,
            ai_used=ai_used,
            repro_ran=args.verify_repro,
            receipt_path=args.receipt,
        )
    print(json.dumps(res.to_dict(), indent=2) if args.json else format_result_human(args.command, res))
    return 0 if res.passed else 1


def run_check_command(args: argparse.Namespace) -> int:
    try:
        return _run_gate(args)
    except ReproTerminated as exc:
        with suppress(OSError):
            print(f"Terminated ({exc}).", file=sys.stderr)
        return 128 + exc.signum
    except (ConfigError, GitError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


def run_verify_command(args: argparse.Namespace) -> int:
    try:
        return _run_gate(args)
    except ReproTerminated as exc:
        with suppress(OSError):
            print(f"Terminated ({exc}).", file=sys.stderr)
        return 128 + exc.signum
    except (ConfigError, GitError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
