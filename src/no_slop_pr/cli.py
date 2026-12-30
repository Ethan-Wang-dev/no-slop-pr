"""Command-line interface for `no-slop-pr`."""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from typing import Sequence

from no_slop_pr import __version__
from no_slop_pr.checks import CheckResult, run_check
from no_slop_pr.config import (
    DEFAULT_CONFIG_FILENAME,
    VALID_PROFILES,
    ConfigError,
    load_config,
    render_config_yaml,
)
from no_slop_pr.git_ops import GitError, get_hook_path, get_repo_root
from no_slop_pr.verify import VerifyResult, receipt_template, verify_receipt

PRE_PUSH_HOOK_CONTENT = """#!/usr/bin/env sh
# Installed by `no-slop-pr init --hook`.
# Runs objective pre-push checks before commits leave your machine.
set -eu

if command -v no-slop-pr >/dev/null 2>&1; then
  exec no-slop-pr check
elif command -v python3 >/dev/null 2>&1; then
  exec python3 -m no_slop_pr check
else
  echo "no-slop-pr: neither 'no-slop-pr' nor 'python3' found in PATH" >&2
  exit 2
fi
"""


def _format_finding(prefix: str, code: str, message: str, file: str | None, line: int | None) -> str:
    loc = ""
    if file and line is not None:
        loc = f"{file}:{line}: "
    elif file:
        loc = f"{file}: "
    return f"  {prefix} [{code}] {loc}{message}"


def format_check_human(res: CheckResult) -> str:
    status = "PASS" if res.passed else f"FAIL ({len(res.errors)} error(s))"
    lines = [
        f"no-slop-pr check: {status} (profile={res.profile}, base={res.base_ref}, head={res.head_sha[:10]})",
        (
            f"diff: prod={len(res.metrics.prod_files)} file(s) "
            f"(+{res.metrics.prod_added}/-{res.metrics.prod_deleted}, net {res.metrics.prod_net:+d}) | "
            f"test={len(res.metrics.test_files)} file(s) "
            f"(+{res.metrics.test_added}/-{res.metrics.test_deleted}, net {res.metrics.test_net:+d}) | "
            f"doc={len(res.metrics.doc_files)} file(s)"
        ),
    ]
    if res.errors:
        lines.append("ERRORS:")
        for f in res.errors:
            lines.append(_format_finding("-", f.code, f.message, f.file, f.line))
    if res.warnings:
        lines.append("WARNINGS:")
        for f in res.warnings:
            lines.append(_format_finding("!", f.code, f.message, f.file, f.line))
    return "\n".join(lines)


def format_verify_human(res: VerifyResult) -> str:
    status = "PASS" if res.passed else f"FAIL ({len(res.errors)} error(s))"
    lines = [
        f"no-slop-pr verify: {status} (profile={res.profile}, head={res.head_sha[:10]}, receipt={res.receipt_path})",
    ]
    if res.check_result is not None:
        m = res.check_result.metrics
        lines.append(
            f"diff: prod={len(m.prod_files)} file(s) (+{m.prod_added}/-{m.prod_deleted}, net {m.prod_net:+d}) | "
            f"test={len(m.test_files)} file(s) (+{m.test_added}/-{m.test_deleted}, net {m.test_net:+d}) | "
            f"doc={len(m.doc_files)} file(s)"
        )
    if res.errors:
        lines.append("ERRORS:")
        for f in res.errors:
            lines.append(_format_finding("-", f.code, f.message, f.file, f.line))
    if res.warnings:
        lines.append("WARNINGS:")
        for f in res.warnings:
            lines.append(_format_finding("!", f.code, f.message, f.file, f.line))
    return "\n".join(lines)


def _add_common_check_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", default=".", help="Path inside git repository (default: .)")
    parser.add_argument("--base", default=None, help="Base git ref (default: auto-detect)")
    parser.add_argument(
        "--profile",
        choices=VALID_PROFILES,
        default=None,
        help="Built-in profile override (oss-pr | internal-dev)",
    )
    parser.add_argument("--config", default=None, help="Explicit path to .no-slop-pr.yml")
    parser.add_argument(
        "--no-config",
        action="store_true",
        help="Ignore repository .no-slop-pr.yml and use built-in defaults",
    )
    parser.add_argument(
        "--draft",
        action="append",
        default=[],
        help="Path to PR/Issue draft text file to scan (repeatable)",
    )
    parser.add_argument(
        "--fake-timers",
        action="store_true",
        help="Treat sleep/setTimeout calls in tests as controlled by fake timers",
    )
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow uncommitted modifications in tracked files",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="no-slop-pr",
        description="Deterministic pre-push quality gate for AI-assisted pull requests.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    check_p = sub.add_parser(
        "check",
        help="Run zero-token objective checks on git diff, commits, and optional drafts",
    )
    _add_common_check_flags(check_p)

    verify_p = sub.add_parser(
        "verify",
        help="Verify an independent cross-review receipt against live HEAD and objective checks",
    )
    verify_p.add_argument(
        "--receipt",
        default=None,
        help="Path to review receipt JSON (stored outside git)",
    )
    verify_p.add_argument(
        "--template",
        action="store_true",
        help="Print the slim receipt JSON template and exit",
    )
    verify_p.add_argument(
        "--author",
        default=None,
        help="PR author handle used to verify existing_issue_author is third-party",
    )
    verify_p.add_argument(
        "--skip-check",
        action="store_true",
        help="Skip objective `check` rules and only validate the receipt + live HEAD binding",
    )
    _add_common_check_flags(verify_p)

    sub.add_parser(
        "template",
        help="Print the slim independent-review receipt JSON template",
    )

    init_p = sub.add_parser(
        "init",
        help="Write a starter .no-slop-pr.yml and/or install a safe pre-push hook",
    )
    init_p.add_argument("--repo", default=".", help="Path inside git repository (default: .)")
    init_p.add_argument(
        "--profile",
        choices=VALID_PROFILES,
        default="oss-pr",
        help="Starter profile for .no-slop-pr.yml (default: oss-pr)",
    )
    init_p.add_argument(
        "--hook",
        action="store_true",
        help="Also install .git/hooks/pre-push",
    )
    init_p.add_argument(
        "--hook-only",
        action="store_true",
        help="Install .git/hooks/pre-push without writing .no-slop-pr.yml",
    )
    init_p.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing .no-slop-pr.yml or .git/hooks/pre-push",
    )

    return parser


def _cmd_check(args: argparse.Namespace) -> int:
    for dp in args.draft:
        if not os.path.isfile(dp):
            print(f"Error: draft file not found: {dp}", file=sys.stderr)
            return 2

    repo_root = get_repo_root(args.repo)
    cfg = load_config(
        repo_root,
        config_path=args.config,
        profile_override=args.profile,
        no_config=args.no_config,
    )
    res = run_check(
        repo_root,
        cfg,
        base_ref=args.base,
        draft_paths=args.draft,
        fake_timers=args.fake_timers,
        allow_dirty=args.allow_dirty,
    )
    if args.json:
        print(json.dumps(res.to_dict(), indent=2))
    else:
        print(format_check_human(res))
    return 0 if res.passed else 1


def _cmd_verify(args: argparse.Namespace) -> int:
    if args.template:
        print(json.dumps(receipt_template(), indent=2))
        return 0
    if not args.receipt:
        print("Error: --receipt <path> is required (or pass --template)", file=sys.stderr)
        return 2
    for dp in args.draft:
        if not os.path.isfile(dp):
            print(f"Error: draft file not found: {dp}", file=sys.stderr)
            return 2

    repo_root = get_repo_root(args.repo)
    cfg = load_config(
        repo_root,
        config_path=args.config,
        profile_override=args.profile,
        no_config=args.no_config,
    )
    res = verify_receipt(
        repo_root,
        args.receipt,
        cfg,
        base_ref=args.base,
        draft_paths=args.draft,
        pr_author=args.author,
        fake_timers=args.fake_timers,
        allow_dirty=args.allow_dirty,
        skip_check=args.skip_check,
    )
    if args.json:
        print(json.dumps(res.to_dict(), indent=2))
    else:
        print(format_verify_human(res))
    return 0 if res.passed else 1


def _cmd_init(args: argparse.Namespace) -> int:
    repo_root = get_repo_root(args.repo)
    write_cfg = not args.hook_only
    write_hook = args.hook or args.hook_only

    cfg_path = os.path.join(repo_root, DEFAULT_CONFIG_FILENAME)
    hook_path = get_hook_path(repo_root, "pre-push")

    conflicts: list[str] = []
    if write_cfg and os.path.exists(cfg_path) and not args.force:
        conflicts.append(cfg_path)
    if write_hook and os.path.exists(hook_path) and not args.force:
        conflicts.append(hook_path)

    if conflicts:
        for path in conflicts:
            print(
                f"Refusing to overwrite existing file: {path} (pass --force to overwrite)",
                file=sys.stderr,
            )
        return 1

    created: list[str] = []
    if write_cfg:
        with open(cfg_path, "w", encoding="utf-8") as fh:
            fh.write(render_config_yaml(args.profile))
        created.append(cfg_path)

    if write_hook:
        os.makedirs(os.path.dirname(hook_path), exist_ok=True)
        with open(hook_path, "w", encoding="utf-8") as fh:
            fh.write(PRE_PUSH_HOOK_CONTENT)
        current_mode = os.stat(hook_path).st_mode
        os.chmod(hook_path, current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        created.append(hook_path)

    for path in created:
        print(f"Wrote {path}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        if args.command == "template":
            print(json.dumps(receipt_template(), indent=2))
            return 0
        if args.command == "check":
            return _cmd_check(args)
        if args.command == "verify":
            return _cmd_verify(args)
        if args.command == "init":
            return _cmd_init(args)
        print(f"Error: unknown command {args.command!r}", file=sys.stderr)
        return 2
    except (ConfigError, GitError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
