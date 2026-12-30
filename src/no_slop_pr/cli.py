"""Command-line interface for `no-slop-pr` (Layer 2)."""

from __future__ import annotations

import argparse
from typing import Callable, Sequence

from no_slop_pr import __version__
from no_slop_pr.agent_runner import AGENT_CHOICES
from no_slop_pr.commands.gate import run_check_command, run_verify_command
from no_slop_pr.commands.init import DEFAULT_SKILL_DIR, run_init_command
from no_slop_pr.commands.review import run_review_command
from no_slop_pr.commands.triage import TRIAGE_MODES, run_triage_command
from no_slop_pr.config import VALID_PROFILES

_DISPATCH: dict[str, Callable[[argparse.Namespace], int]] = {
    "triage": run_triage_command,
    "check": run_check_command,
    "verify": run_verify_command,
    "review": run_review_command,
    "init": run_init_command,
}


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
    parser = argparse.ArgumentParser(prog="no-slop-pr", description="End-to-end CLI and Agent Skill toolkit for zero-slop PRs.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    tp = sub.add_parser("triage", help="Run pre-code 7-question kill-switch on a bug idea before branching")
    tp.add_argument("--idea", default=None, help="Candidate bug-fix idea text (alternative to --idea-file or piped stdin)")
    tp.add_argument("--idea-file", default=None, help="File containing the candidate bug-fix idea")
    tp.add_argument("--mode", choices=TRIAGE_MODES, default="contributor", help="Audience framing: contributor (default) or maintainer self-audit")
    tp.add_argument("--issue-url", default=None, help="Optional linked GitHub issue (https://github.com/<owner>/<repo>/issues/<n>)")
    tp.add_argument("--agent", choices=AGENT_CHOICES, default="auto", help="Agent CLI adapter (default: auto = first of claude, codex, gemini on PATH)")
    tp.add_argument("--cmd", default=None, help="Command for --agent custom (shlex-split, no shell; prompt on stdin or via {prompt_file})")
    tp.add_argument("--model", default=None, help="Model passed to the agent CLI (ignored for custom)")
    tp.add_argument("--timeout", type=int, default=360, help="Agent CLI timeout in seconds (default: 360)")
    tp.add_argument("--print-prompt", action="store_true", help="Print the assembled triage prompt and exit without running an agent")
    tp.add_argument("--json", action="store_true", help="Emit JSON output")
    tp.add_argument("--repo", default=".", help="Path inside git repository (default: .)")
    tp.add_argument("--config", default=None, help="Explicit path to .no-slop-pr.yml")
    tp.add_argument("--no-config", action="store_true", help="Ignore base-branch .no-slop-pr.yml")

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

    ip = sub.add_parser("init", help="Write starter config, install pre-push hook or Agent Skill, or print agent instructions")
    ip.add_argument("--repo", default=".", help="Path inside git repository (default: .)")
    ip.add_argument("--profile", choices=VALID_PROFILES, default="oss-pr", help="Starter profile")
    ip.add_argument("--hook", action="store_true", help="Also install .git/hooks/pre-push")
    ip.add_argument("--hook-only", action="store_true", help="Install hook without writing config")
    ip.add_argument("--skill", action="store_true", help="Install bundled no-slop-pr Agent Skill (SKILL.md + references)")
    ip.add_argument("--skill-dir", default=None, help=f"Target directory for --skill (default: {DEFAULT_SKILL_DIR} inside repo)")
    ip.add_argument("--agent", action="store_true", help="Print a copy-pasteable AGENTS.md / CLAUDE.md workflow block")
    ip.add_argument("--force", action="store_true", help="Overwrite existing config, hook, or skill files")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    return _DISPATCH[args.command](args)
