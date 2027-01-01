"""Command-line interface for `no-slop-pr` (Layer 2)."""

from __future__ import annotations

import argparse
import sys
from typing import Callable, Sequence

from no_slop_pr import __version__
from no_slop_pr.agent_runner import AGENT_CHOICES
from no_slop_pr.commands.gate import run_check_command, run_verify_command
from no_slop_pr.commands.init import DEFAULT_SKILL_DIR, run_init_command
from no_slop_pr.commands.review import run_review_command
from no_slop_pr.commands.run import run_pipeline_command
from no_slop_pr.commands.triage import TRIAGE_KINDS, TRIAGE_MODES, run_triage_command
from no_slop_pr.config import (
    MAX_RUN_ROUNDS,
    MIN_RUN_ROUNDS,
    VALID_ISSUE_POLICIES,
    VALID_PROFILES,
    VALID_REVIEW_LANES,
    VALID_TIERS,
)

_DISPATCH: dict[str, Callable[[argparse.Namespace], int]] = {
    "triage": run_triage_command,
    "check": run_check_command,
    "verify": run_verify_command,
    "review": run_review_command,
    "run": run_pipeline_command,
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


def _add_repro_flags(p: argparse.ArgumentParser) -> None:
    group = p.add_argument_group("reverse verification (CHK-REPRO-REVERSE)")
    group.add_argument(
        "--verify-repro",
        action="store_true",
        help="Run changed tests against merge-base and head in off-repo detached worktrees (executes configured commands)",
    )
    group.add_argument(
        "--kind",
        choices=("fix", "feature", "refactor", "other"),
        default=None,
        help="Change kind; with 'fix', REPRO_NOT_SENSITIVE exits 1 instead of warning",
    )
    group.add_argument("--repro-setup-cmd", default=None, help="Override repro_verify.setup_cmd")
    group.add_argument("--repro-build-cmd", default=None, help="Override repro_verify.build_cmd")
    group.add_argument("--repro-test-cmd", default=None, help="Override repro_verify.test_cmd")
    group.add_argument("--repro-junit-path", default=None, help="Override repro_verify.junit_path")
    group.add_argument(
        "--repro-workdir",
        default=None,
        help="Directory for temporary repro worktrees (must not exist and must be outside the repo)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="no-slop-pr", description="End-to-end CLI and Agent Skill toolkit for zero-slop PRs.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    tp = sub.add_parser("triage", help="Run pre-code 7-question kill-switch on a bug idea before branching")
    tp.add_argument("--idea", default=None, help="Candidate bug-fix idea text (alternative to --idea-file or piped stdin)")
    tp.add_argument("--idea-file", default=None, help="File containing the candidate bug-fix idea")
    tp.add_argument("--mode", choices=TRIAGE_MODES, default="contributor", help="Audience framing: contributor (default) or maintainer self-audit")
    tp.add_argument(
        "--kind",
        choices=TRIAGE_KINDS,
        default="self_found",
        help="Candidate kind: self_found (default), user_bug (user-reported bug), or feature (always requires an issue first)",
    )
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

    cp = sub.add_parser("check", help="Run objective diff, commit, draft, and optional boundaries: import checks")
    _add_common_flags(cp)
    cp.add_argument("--head", default=None, help="Head git ref to inspect (default: HEAD)")
    cp.add_argument(
        "--tier",
        choices=VALID_TIERS,
        default=None,
        help="Budget tier for oss-pr (L1: <=35 net prod lines, default; L2: <=70 net prod lines; feature: feature PR budget)",
    )
    cp.add_argument("--ai-used", choices=("yes", "no"), default=None, help="Declare whether AI tools were used for this change")
    cp.add_argument("--pr-body-file", default=None, help="File containing the PR body, used to verify a required disclosure")
    cp.add_argument(
        "--budget-exempt",
        default=None,
        help="Single-line reason exempting blocking line budgets for this run (does not exempt secret, path, trailer, or structural errors)",
    )
    _add_repro_flags(cp)

    vp = sub.add_parser("verify", help="Verify an independent review receipt + live HEAD + checks")
    vp.add_argument("--receipt", default=None, help="Path to review receipt JSON (stored outside git)")
    vp.add_argument("--template", action="store_true", help="Print the slim receipt JSON template and exit")
    vp.add_argument("--author", default=None, help="PR author handle to check third-party issue reporter")
    vp.add_argument("--skip-check", action="store_true", help="Only validate receipt + live HEAD binding")
    vp.add_argument(
        "--ai-used",
        choices=("yes", "no"),
        default=None,
        help="Declare whether AI tools were used; if omitted, verify warns unless a commit trailer shows AI use",
    )
    vp.add_argument("--pr-body-file", default=None, help="File containing the PR body, used to verify a required disclosure")
    _add_common_flags(vp)
    _add_repro_flags(vp)

    rp = sub.add_parser("review", help="Run a local agent CLI as adversarial reviewer, write a receipt, then verify it")
    rp.add_argument("--repo", default=".", help="Path inside git repository (default: .)")
    rp.add_argument("--base", default=None, help="Base git ref (default: auto-detect)")
    rp.add_argument("--head", default="HEAD", help="Head git ref to review (default: HEAD)")
    rp.add_argument("--agent", choices=AGENT_CHOICES, default="auto", help="Agent CLI adapter (default: auto = first of claude, codex, gemini on PATH)")
    rp.add_argument("--cmd", default=None, help="Command for --agent custom (shlex-split, no shell; prompt is sent on stdin, or, if a token contains {prompt_file}, written to a temp file whose path replaces it and stdin is empty)")
    rp.add_argument("--model", default=None, help="Reviewer model passed to the agent CLI (ignored for custom)")
    rp.add_argument("--author-model", default=None, help="Model that wrote the change; auto picks a different-family reviewer (required for verify to pass unless waived)")
    rp.add_argument("--allow-unspecified-author", action="store_true", help="Waive the distinct reviewer-model check when --author-model is not given")
    rp.add_argument("--pr-body", "--pr-body-file", "--draft", dest="pr_body", default=None, help="PR description file passed to the reviewer as untrusted context (aliases: --pr-body-file, --draft)")
    rp.add_argument("--ai-used", choices=("yes", "no"), default=None, help="Declare whether AI tools were used for this change")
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
    _add_repro_flags(rp)
    rp.add_argument(
        "--allow-untrusted-exec",
        action="store_true",
        help="Required with --verify-repro in review: acknowledges PR branch code will be executed (not a sandbox)",
    )

    ip = sub.add_parser("init", help="Write starter config, install pre-push hook or Agent Skill, or print agent instructions")
    ip.add_argument("--repo", default=".", help="Path inside git repository (default: .)")
    ip.add_argument("--profile", choices=VALID_PROFILES, default="oss-pr", help="Starter profile")
    ip.add_argument("--hook", action="store_true", help="Also install .git/hooks/pre-push")
    ip.add_argument("--hook-only", action="store_true", help="Install hook without writing config")
    ip.add_argument("--skill", action="store_true", help="Install bundled no-slop-pr Agent Skill (SKILL.md + references)")
    ip.add_argument("--skill-dir", default=None, help=f"Target directory for --skill (default: {DEFAULT_SKILL_DIR} inside repo)")
    ip.add_argument("--agent", action="store_true", help="Print a copy-pasteable AGENTS.md / CLAUDE.md workflow block")
    ip.add_argument("--force", action="store_true", help="Overwrite existing config, hook, or skill files")

    bp = sub.add_parser("run", help="Run local blueprint Bug-to-PR closed-loop pipeline (stops before git push)")
    bp.add_argument("--brief", default=None, help="Local TaskBrief file (.md or .json)")
    bp.add_argument("--issue", default=None, help="GitHub Issue URL (https://github.com/<owner>/<repo>/issues/<n>); always treated as untrusted")
    bp.add_argument("--resume", default=None, help="Resume an interrupted run from checkpoint directory or state.json")
    bp.add_argument("--repo", default=".", help="Path inside git repository (default: .)")
    bp.add_argument("--base", default=None, help="Base git ref (default: auto-detect, preferring origin/main)")
    bp.add_argument("--profile", choices=VALID_PROFILES, default=None, help="Built-in gate profile override (default: config or oss-pr)")
    bp.add_argument("--mode", choices=TRIAGE_MODES, default=None, help="Triage audience mode (default: contributor)")
    bp.add_argument("--config", default=None, help="Explicit path to .no-slop-pr.yml")
    bp.add_argument("--no-config", action="store_true", default=None, help="Ignore base-branch .no-slop-pr.yml")
    bp.add_argument("--coder-agent", choices=AGENT_CHOICES, default=None, help="Coding agent CLI adapter (claude, codex, gemini, custom, or auto; default: auto)")
    bp.add_argument("--coder-cmd", default=None, help="Command for --coder-agent custom (shlex-split, supports {prompt_file})")
    bp.add_argument("--coder-model", default=None, help="Model id for the coding agent (must differ from --reviewer-model unless --allow-same-model)")
    bp.add_argument("--coder-retry-agent", choices=AGENT_CHOICES, default=None, help="Coding agent CLI adapter for Round >= 2 escalation (defaults to --coder-agent)")
    bp.add_argument("--coder-retry-cmd", default=None, help="Command for --coder-retry-agent custom (defaults to --coder-cmd)")
    bp.add_argument("--coder-retry-model", default=None, help="Optional model id for Round >= 2 coder escalation (overrides run.coder_retry_model; must differ from reviewer model(s) unless --allow-same-model)")
    bp.add_argument("--reviewer-agent", choices=AGENT_CHOICES, default=None, help="Reviewer agent CLI adapter (claude, codex, gemini, custom, or auto; default: auto)")
    bp.add_argument("--reviewer-cmd", default=None, help="Command for --reviewer-agent custom (shlex-split, supports {prompt_file})")
    bp.add_argument("--reviewer-model", default=None, help="Model id for the independent reviewer (must differ from --coder-model unless --allow-same-model)")
    bp.add_argument("--review-lane", choices=VALID_REVIEW_LANES, default=None, help="Review lane routing: auto (L1=fast, L2=dual; default), fast (single review), or dual (Angle A + Angle B strict maintainer review)")
    bp.add_argument("--angle-b-agent", choices=AGENT_CHOICES, default=None, help="Independent Angle B strict-maintainer reviewer CLI adapter (defaults to --reviewer-agent in a fresh session)")
    bp.add_argument("--angle-b-cmd", default=None, help="Command for --angle-b-agent custom (defaults to --reviewer-cmd)")
    bp.add_argument("--angle-b-model", default=None, help="Model id for Angle B reviewer (defaults to --reviewer-model; must differ from coder model(s) unless --allow-same-model)")
    bp.add_argument("--triage-agent", choices=AGENT_CHOICES, default=None, help="Triage agent CLI adapter (defaults to --reviewer-agent; needs read-only local repo access, whereas --reviewer-agent can be diff-only/tool-less)")
    bp.add_argument("--triage-cmd", default=None, help="Command for --triage-agent custom (defaults to --reviewer-cmd)")
    bp.add_argument("--triage-model", default=None, help="Model id for triage (defaults to --reviewer-model)")
    bp.add_argument("--allow-same-model", action="store_true", default=None, help="Allow identical coder/reviewer model ids for local debugging only")
    bp.add_argument("--repro-cmd", default=None, help="Explicit reproduction command (must fail on base before fix)")
    bp.add_argument("--repro-file", action="append", default=[], help="Repo-relative reproduction file to SHA-256 lock alongside --repro-cmd (repeatable)")
    bp.add_argument("--test-cmd", default=None, help="Regression test command run after fix (must pass)")
    bp.add_argument("--setup-cmd", default=None, help="Optional worktree bootstrap command run right after creating the worktree (overrides run.setup_cmd; pass empty string to disable)")
    bp.add_argument("--hydrate-max-bytes", type=int, default=None, help="Max UTF-8 bytes for deterministic zero-token pre-hydration context (0 disables; default: config or 25000)")
    bp.add_argument("--no-hydrate", action="store_true", help="Disable deterministic zero-token pre-hydration (equivalent to --hydrate-max-bytes 0)")
    bp.add_argument("--max-tokens", type=int, default=None, help="Optional total token budget hard-stop across LLM stages (resumable if raised on --resume)")
    bp.add_argument("--max-cost-usd", type=float, default=None, help="Optional total USD cost budget hard-stop across LLM stages (resumable if raised on --resume)")
    bp.add_argument("--no-max-cost-usd", action="store_true", help="Disable USD cost budget hard-stop (overrides config and persisted --max-cost-usd on --resume)")
    bp.add_argument("--max-rounds", type=int, default=None, help=f"Maximum bounded fix/review rounds ({MIN_RUN_ROUNDS}..{MAX_RUN_ROUNDS}; default: config or 2)")
    bp.add_argument("--timeout", type=int, default=360, help="Per-agent step timeout in seconds (default: 360)")
    bp.add_argument("--cmd-timeout", type=int, default=180, help="Per local shell command timeout in seconds (default: 180)")
    bp.add_argument("--state-dir", default=None, help="Off-repo directory for checkpoints and artifacts")
    bp.add_argument("--worktree-dir", default=None, help="Off-repo directory for isolated git worktree (default: <state-dir>/worktree)")
    bp.add_argument("--branch", default=None, help="Feature branch name for isolated worktree")
    bp.add_argument("--skip-triage", action="store_true", help="Skip pre-code triage for already-triaged tasks")
    bp.add_argument("--skip-repro", action="store_true", help="Skip repro-first Red phase (not recommended unless workflow has no runnable repro)")
    bp.add_argument("--dry-run", action="store_true", help="Validate inputs and print blueprint plan without creating a worktree or running agents")
    bp.add_argument("--allow-repro-edit", action="store_true", default=None, help="Allow Fix step to modify locked reproduction test files")
    bp.add_argument("--issue-policy", choices=VALID_ISSUE_POLICIES, default=None, help="How linked issues lift COLD_PATH_PRECONDITIONS (require-endorsement, always-strict, trust-issue)")
    bp.add_argument("--confirmed-issue", action="store_true", default=None, help="One-off override vouching for a linked issue to lift COLD_PATH_PRECONDITIONS")
    bp.add_argument("--verify-baseline", action="store_true", help="Run --test-cmd before Repro/Fix to assert a clean baseline")
    bp.add_argument("--keep-worktree", action=argparse.BooleanOptionalAction, default=None, help="Keep isolated worktree on completion/escalation (default: true)")
    bp.add_argument("--cleanup-on-drop", action=argparse.BooleanOptionalAction, default=None, help="Clean up worktree if triage returns DROP (default: true)")
    bp.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    try:
        return _DISPATCH[args.command](args)
    except KeyboardInterrupt:
        print("Interrupted (SIGINT).", file=sys.stderr)
        return 130
