"""Command-line interface for `no-slop-pr`."""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from typing import Sequence

from no_slop_pr import __version__
from no_slop_pr.checks import CheckResult, Finding, run_check
from no_slop_pr.config import DEFAULT_CONFIG_FILENAME, VALID_PROFILES, ConfigError, load_config, render_config_yaml
from no_slop_pr.git_ops import GitError, detect_base_ref, get_hook_path, get_repo_root
from no_slop_pr.review import AGENT_CHOICES, run_review_command
from no_slop_pr.verify import VerifyResult, receipt_template, verify_receipt

_FALLBACK_HOOK = (
    "#!/usr/bin/env sh\nset -eu\n[ \"${NO_SLOP_PR_SKIP:-0}\" = \"1\" ] && exit 0\n"
    "HEAD_SHA=\"$(git rev-parse HEAD 2>/dev/null || true)\"\nRUN=0\n"
    "while read -r ref sha _ _; do\n  case \"$sha\" in ''|0000000000000000000000000000000000000000|0000000000000000000000000000000000000000000000000000000000000000) continue ;; esac\n"
    "  case \"$ref\" in refs/tags/*) continue ;; esac\n  [ \"$sha\" = \"$HEAD_SHA\" ] && RUN=1\ndone\n"
    "[ \"$RUN\" = \"0\" ] && exit 0\n"
    "command -v no-slop-pr >/dev/null 2>&1 && exec no-slop-pr check\nexec python3 -m no_slop_pr check\n"
)


def _load_hook_template() -> str:
    candidate = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "hooks", "pre-push.example"))
    try:
        with open(candidate, "r", encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return _FALLBACK_HOOK


def _format_finding(prefix: str, f: Finding) -> str:
    loc = f"{f.file}:{f.line}: " if f.file and f.line is not None else (f"{f.file}: " if f.file else "")
    return f"  {prefix} [{f.code}] {loc}{f.message}"


def format_result_human(command: str, res: CheckResult | VerifyResult) -> str:
    status = "PASS" if res.passed else f"FAIL ({len(res.errors)} error(s))"
    if isinstance(res, VerifyResult):
        header = f"no-slop-pr {command}: {status} (profile={res.profile}, head={res.head_sha[:10]}, receipt={res.receipt_path})"
        metrics = res.check_result.metrics if res.check_result else None
    else:
        header = f"no-slop-pr {command}: {status} (profile={res.profile}, base={res.base_ref}, head={res.head_sha[:10]})"
        metrics = res.metrics
    lines = [header]
    if metrics is not None:
        lines.append(
            f"diff: prod={len(metrics.prod_files)} file(s) (+{metrics.prod_added}/-{metrics.prod_deleted}, net {metrics.prod_net:+d}) | "
            f"test={len(metrics.test_files)} file(s) (+{metrics.test_added}/-{metrics.test_deleted}, net {metrics.test_net:+d}) | "
            f"doc={len(metrics.doc_files)} file(s)"
        )
    if res.errors:
        lines.extend(["ERRORS:", *(_format_finding("-", f) for f in res.errors)])
    if res.warnings:
        lines.extend(["WARNINGS:", *(_format_finding("!", f) for f in res.warnings)])
    return "\n".join(lines)


def _validate_drafts(draft_paths: list[str]) -> None:
    for dp in draft_paths:
        if not os.path.isfile(dp):
            raise ConfigError(f"Draft file not found: {dp}")
        if not os.access(dp, os.R_OK):
            raise ConfigError(f"Draft file is not readable: {dp}")


def _add_common_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--repo", default=".", help="Path inside git repository (default: .)")
    p.add_argument("--base", default=None, help="Base git ref (default: auto-detect)")
    p.add_argument("--profile", choices=VALID_PROFILES, default=None, help="Built-in profile override")
    p.add_argument("--config", default=None, help="Explicit path to .no-slop-pr.yml")
    p.add_argument("--no-config", action="store_true", help="Ignore base-branch .no-slop-pr.yml")
    p.add_argument("--draft", action="append", default=[], help="PR/Issue draft text file to scan (repeatable)")
    p.add_argument("--fake-timers", action="store_true", help="Allow test sleeps under fake timers")
    p.add_argument("--allow-dirty", action="store_true", help="Allow uncommitted tracked changes")
    p.add_argument("--json", action="store_true", help="Emit JSON output")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="no-slop-pr", description="Pre-push quality gate for AI-assisted PRs.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    cp = sub.add_parser("check", help="Run objective diff, commit, and draft checks")
    _add_common_flags(cp)
    cp.add_argument("--head", default=None, help="Head git ref to inspect (default: HEAD)")

    vp = sub.add_parser("verify", help="Verify an independent review receipt + live HEAD + checks")
    vp.add_argument("--receipt", default=None, help="Path to review receipt JSON (stored outside git)")
    vp.add_argument("--template", action="store_true", help="Print the slim receipt JSON template and exit")
    vp.add_argument("--author", default=None, help="PR author handle to check third-party issue reporter")
    vp.add_argument("--skip-check", action="store_true", help="Only validate receipt + live HEAD binding")
    _add_common_flags(vp)

    rp = sub.add_parser("review", help="Run a local agent CLI as adversarial reviewer, write a receipt, then verify it")
    rp.add_argument("--repo", default=".", help="Path inside git repository (default: .)")
    rp.add_argument("--base", default=None, help="Base git ref (default: auto-detect)")
    rp.add_argument("--head", default="HEAD", help="Head git ref to review (default: HEAD)")
    rp.add_argument("--agent", choices=AGENT_CHOICES, default="auto", help="Agent CLI adapter (default: auto = first of claude, codex, gemini on PATH)")
    rp.add_argument("--cmd", default=None, help="Command for --agent custom (shlex-split, no shell; prompt is sent on stdin, or, if a token contains {prompt_file}, written to a temp file whose path replaces it and stdin is empty)")
    rp.add_argument("--model", default=None, help="Reviewer model passed to the agent CLI (ignored for custom)")
    rp.add_argument("--author-model", default=None, help="Model that wrote the change; auto picks a different-family reviewer (required for verify to pass unless waived)")
    rp.add_argument("--allow-unspecified-author", action="store_true", help="Waive the distinct reviewer-model check when --author-model is not given")
    rp.add_argument("--pr-body", "--draft", dest="pr_body", default=None, help="PR description file passed to the reviewer as untrusted context (alias: --draft)")
    rp.add_argument("--issue-url", default=None, help="Linked GitHub issue (https://github.com/<owner>/<repo>/issues/<n>) passed as untrusted context and recorded in the receipt")
    rp.add_argument("--issue-author", default=None, help="GitHub login of the issue reporter (needs --issue-url); a third-party reporter lifts the niche-preconditions cap")
    rp.add_argument("--timeout", type=int, default=360, help="Agent CLI timeout in seconds (default: 360)")
    rp.add_argument("--out", default=None, help="Receipt output path outside the repo (default: new file in system temp dir)")
    rp.add_argument("--print-prompt", action="store_true", help="Print the assembled review prompt and exit without running an agent")
    rp.add_argument("--skip-check", action="store_true", help="Verify receipt + HEAD binding only, skip objective checks")
    rp.add_argument("--profile", choices=VALID_PROFILES, default=None, help="Built-in profile override")
    rp.add_argument("--config", default=None, help="Explicit path to .no-slop-pr.yml")
    rp.add_argument("--no-config", action="store_true", help="Ignore base-branch .no-slop-pr.yml")
    rp.add_argument("--json", action="store_true", help="Emit JSON output")

    ip = sub.add_parser("init", help="Write starter .no-slop-pr.yml and/or install pre-push hook")
    ip.add_argument("--repo", default=".", help="Path inside git repository (default: .)")
    ip.add_argument("--profile", choices=VALID_PROFILES, default="oss-pr", help="Starter profile")
    ip.add_argument("--hook", action="store_true", help="Also install .git/hooks/pre-push")
    ip.add_argument("--hook-only", action="store_true", help="Install hook without writing config")
    ip.add_argument("--force", action="store_true", help="Overwrite existing config or hook")
    return parser


def _cmd_init(args: argparse.Namespace) -> int:
    repo_root = get_repo_root(args.repo)
    targets: list[tuple[str, str, bool]] = []
    if not args.hook_only:
        targets.append((os.path.join(repo_root, DEFAULT_CONFIG_FILENAME), render_config_yaml(args.profile), False))
    if args.hook or args.hook_only:
        targets.append((get_hook_path(repo_root, "pre-push"), _load_hook_template(), True))

    conflicts = [path for path, _, _ in targets if os.path.lexists(path) and not args.force]
    if conflicts:
        for path in conflicts:
            print(f"Refusing to overwrite existing file: {path} (pass --force to overwrite)", file=sys.stderr)
        return 1

    for path, content, make_exec in targets:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.islink(path):
            os.unlink(path)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        if make_exec:
            os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        print(f"Wrote {path}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        if args.command == "init":
            return _cmd_init(args)
        if args.command == "review":
            return run_review_command(args)
        if args.command == "verify" and args.template:
            print(json.dumps(receipt_template(), indent=2))
            return 0
        if args.command == "verify" and not args.receipt:
            print("Error: --receipt <path> is required (or pass --template)", file=sys.stderr)
            return 2

        _validate_drafts(args.draft)
        repo_root = get_repo_root(args.repo)
        base_ref = detect_base_ref(repo_root, args.base)
        cfg = load_config(repo_root, base_ref=base_ref, config_path=args.config, profile_override=args.profile, no_config=args.no_config)
        explicit_cfg = bool(args.config)
        common = dict(base_ref=base_ref, draft_paths=args.draft, fake_timers=args.fake_timers, allow_dirty=args.allow_dirty, explicit_config=explicit_cfg)

        res: CheckResult | VerifyResult = (
            run_check(repo_root, cfg, head_ref=args.head, **common)
            if args.command == "check"
            else verify_receipt(repo_root, args.receipt, cfg, pr_author=args.author, skip_check=args.skip_check, **common)
        )
        print(json.dumps(res.to_dict(), indent=2) if args.json else format_result_human(args.command, res))
        return 0 if res.passed else 1
    except (ConfigError, GitError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
