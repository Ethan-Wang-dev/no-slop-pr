---
name: no-slop-pr
description: End-to-end workflow for shipping minimal, verified, zero-slop pull requests. Use when contributing a bug fix to an upstream open-source repository, fixing a local bug with deterministic fail-to-pass verification, or proactively self-auditing your own repository to uncover real bugs (races, silent failures, state leaks, edge-case crashes). Covers both standalone CLI gates (`triage`, `check`, `review`, `verify`, `init`) and the v0.5.0 Blueprint closed-loop runner (`no-slop-pr run`, with L1/L2 review auto-routing, Angle B audit, zero-token pre-hydration, resumable budget stops, declarative `ai_policy`, advisory default budgets, and opt-in `--verify-repro`).
---

# no-slop-pr: End-to-End Zero-Slop PR Workflow

Use this workflow from first bug hypothesis or issue intake through pre-push verification. It pairs two layers:

- **Judgment & engineering discipline**: this Skill (`SKILL.md` + 5 reference playbooks) + independent `triage` and cross-model `review`
- **Deterministic zero-token enforcement**: `check`, `verify`, and the `no-slop-pr run` Blueprint state machine (isolated worktree, SHA-256 locked reproduction tests, protected-path guards, bounded retry)

## Three Tracks, One Bar

1. **External OSS contribution (`--profile oss-pr`, `--mode contributor`)**: Fixing a self-discovered bug (`--brief`) or a third-party GitHub Issue (`--issue <url>`). Respect upstream intake rules, enforce the Issue Endorsement Gate, keep diffs minimal (`L1` <= 35 net prod lines whenever possible), and open an issue first for `L3` or contract-changing work.
2. **Maintainer self-audit (`--mode maintainer`)**: Proactively auditing your own repository to uncover unnoticed real bugs (async races, silent failures, resource/state leaks, boundary crashes) and turn them into lean, review-ready PRs. Outside-PR social friction is removed while reachability, user impact, and minimal-fix rigor stay identical.
3. **Local everyday bug fix (`--brief`, `--profile internal-dev`)**: Running the same fail-to-pass repro lock, origin-level minimal fix, objective checks, and cross-model review on internal feature or bug-fix branches without `oss-pr` line-count caps.

> **First-class rule — `ZERO_SHIP_SUCCESS`:** Returning **zero PRs** after an audit or bug hunt because no candidate cleared triage or review is a win. Killing a synthetic, unreachable, or low-value idea before writing code saves engineering time and protects long-term reviewer trust.

> **Human approval gate:** `no-slop-pr run` always stops locally with an unpushed feature branch, isolated worktree, and synthesized `pr-draft.md`. Never run `git push`, `gh issue create`, or `gh pr create` without explicit human review and approval.

## Reference Playbooks (Read Before Each Stage)

| Stage / Need | Reference File | What It Covers |
| --- | --- | --- |
| Discovery & pre-code triage | [references/bug-discovery-and-triage.md](references/bug-discovery-and-triage.md) | 5-step risk decision tree, entrypoint-to-sink caller proof, two-way asymmetry check, 7-question kill-switch, L1/L2/L3 tiers, Issue Endorsement Gate, Maintainer Self-Audit Playbook |
| Fixing third-party GitHub Issues | [references/external-issue-playbook.md](references/external-issue-playbook.md) | 6-step external issue intake: repo policy, multi-signal collision triage, anti-claim-spam etiquette, `Fixes` vs `Relates to`, scope discipline, symptom-to-code bridging, `--issue-policy` |
| Pre-coding shift-left guardrails | [references/author-antipatterns.md](references/author-antipatterns.md) | 3-question rule-promotion gate + 10 active shift-left prevention rules to read before editing code |
| Minimal fix & deterministic tests | [references/minimal-fix-and-tests.md](references/minimal-fix-and-tests.md) | Infection-origin fixes, 3–5 bullet Invariant Ledger, 6 reverse-edge checks, Stage 3 diff-bloat breaker, 3-config legitimate-usage check, immutable tests, zero-`sleep` concurrency, fail-to-pass lock |
| Review, PR rubric & Issue drafting | [references/review-and-pr-rubric.md](references/review-and-pr-rubric.md) | Premise-collapse `DROP` breaker, subtraction-first & anti-over-engineering ban, Angle A + Angle B dual review, Fast-Lane vs Standard-Lane, 100-point rubric, Bug & Feature Issue SOPs |

## Execution Path A — Blueprint Closed-Loop Runner (`no-slop-pr run`)

Use `no-slop-pr run` when you want the CLI to orchestrate the full deterministic + agentic loop in an isolated off-repo worktree and stop cleanly before `git push`:

```text
Intake & Sanitize -> Triage -> Isolated Worktree -> Repro-First Red Lock
-> Minimal Fix Green -> Deterministic Check -> Cross-Model Review
-> Bounded Retry (<= max_rounds, default 2) -> Local pr-draft.md (no push)
```

### Common Invocations

```sh
# 1. External OSS bug fix from a GitHub Issue (always untrusted, sanitized, endorsement-gated)
no-slop-pr run --issue https://github.com/<owner>/<repo>/issues/<n> \
  --profile oss-pr --mode contributor \
  --coder-agent codex --coder-model <coder-model> \
  --reviewer-agent claude --reviewer-model <reviewer-model>

# 2. Local everyday bug fix from a TaskBrief (.md or .json)
no-slop-pr run --brief bug.md --profile internal-dev \
  --coder-agent claude --coder-model <coder-model> \
  --reviewer-agent codex --reviewer-model <reviewer-model> \
  --repro-cmd "pytest tests/test_parser.py -k test_empty_env" \
  --test-cmd "pytest tests/test_parser.py"

# 3. Maintainer self-audit fix from a local brief
no-slop-pr run --brief audit-finding.md --mode maintainer --profile oss-pr \
  --coder-agent codex --coder-model <coder-model> \
  --reviewer-agent claude --reviewer-model <reviewer-model>

# 4. Preview the resolved plan without creating a worktree or running any agent
no-slop-pr run --brief bug.md --dry-run --coder-model <coder-model> --reviewer-model <reviewer-model>

# 5. Resume cleanly after SIGINT or an interrupted run
no-slop-pr run --resume /path/to/state-dir
```

### Blueprint Operational Rules

- **Pre-hydration**: `run` extracts relevant code from `base_sha` by AST and symbol matching before any LLM call. This costs zero tokens. Cap it with `--hydrate-max-bytes N` (default: config value or `25000`) or disable it with `--no-hydrate`.
- **Review lane**: keep `--review-lane auto` unless the user asks otherwise. It uses `fast` for L1 and `dual` for L2. Large diffs, 3 or more production files, and high-risk paths such as `auth`, `crypto`, or `migration` upgrade to L2.
- **Angle B**: `dual` adds an independent strict-maintainer audit with a 100-point rubric and 4 hard vetoes. L2 needs `>= 90`; forced `dual` on L1 needs `>= 85`. `DROP` aborts the run; `FIX_FIRST` triggers a retry. Select the auditor with `--angle-b-agent`, `--angle-b-cmd`, or `--angle-b-model`.
- **Retry escalation**: from Round 2, `--coder-retry-agent`, `--coder-retry-cmd`, and `--coder-retry-model` select a different coder.
- **Budget stops**: `--max-tokens N` and `--max-cost-usd X` stop the run with `BUDGET_EXCEEDED` and exit `1`. Resuming with the same budget makes no new LLM calls. Ask the user before raising a limit or passing `--no-max-cost-usd`.
- **Worktree setup**: use `--setup-cmd "CMD"` when the worktree needs bootstrapping. Sensitive env vars are stripped on `untrusted` runs.
- **Usage ledger**: never copy content below `<!-- LOCAL-ONLY WORKSPACE FOOTER ... -->` in `pr-draft.md` into a GitHub PR body.

- **Agent roles**: `--triage-agent` defaults to `--reviewer-agent` and **needs read-only local repo access** to trace callers on `HEAD`, whereas `--reviewer-agent` can be diff-only or tool-less (pass a separate `--triage-agent` when your reviewer command has no filesystem access).
- **Model heterogeneity**: `--coder-model` and `--reviewer-model` must come from distinct model families unless `--allow-same-model` is passed explicitly for local debugging.
- **Repro-First Red lock**: The harness proves `repro_command` exits non-zero on unmodified base before coding, SHA-256 locks reproduction files (pass `--repro-file <path>` if an explicit `--repro-cmd` does not name a file directly), and rejects tampering during Fix rounds unless `--allow-repro-edit` is explicitly passed.
- **Untrusted issue safety**: `--issue` inputs strip invisible/bidi controls and HTML/Markdown comments, wrap data in `<untrusted_issue_data>`, enforce `run.protected_paths`, and only lift `COLD_PATH_PRECONDITIONS` when endorsed under `--issue-policy` (`require-endorsement` | `always-strict` | `trust-issue`) or explicit `--confirmed-issue`.

## Execution Path B — Standalone 4-Stage CLI Loop

Use the standalone commands when you are driving edits interactively inside your own coding agent session.

### Stage 1: Discover & Triage (Before Branching or Writing Code)

Read [references/bug-discovery-and-triage.md](references/bug-discovery-and-triage.md) (and [references/external-issue-playbook.md](references/external-issue-playbook.md) if working a third-party issue).

1. Read repository guidance (`CONTRIBUTING.md`, `AGENTS.md`, PR templates) and inspect recent merged vs. closed PRs.
2. Trace an **outermost-entrypoint-to-sink caller chain** on live `main` before proposing any fix. Never guess reachability.
3. Run the pre-code 7-question kill-switch:
   ```sh
   no-slop-pr triage --mode contributor --idea "<concise bug hypothesis and caller path>"
   # Or for auditing your own repository:
   no-slop-pr triage --mode maintainer --idea "<concise bug hypothesis and caller path>"
   # Add --issue-url https://github.com/<owner>/<repo>/issues/<n> when backed by a real user issue
   ```
4. Respect the verdict:
   - `DROP` (exit `1`): Stop immediately. Do not open a branch or write code.
   - `ISSUE_FIRST` (exit `1`): Open or align on an issue first (required for `L3` scope, public contract changes, unsettled two-way asymmetries, or >1 chained niche precondition without an endorsed user issue). See Bug & Feature Issue SOPs in [references/review-and-pr-rubric.md](references/review-and-pr-rubric.md).
   - `GO` (exit `0`): Proceed to Stage 2 with a frozen minimal diff budget.

### Stage 2: Minimal Fix & Honest Deterministic Tests

Read [references/author-antipatterns.md](references/author-antipatterns.md) and [references/minimal-fix-and-tests.md](references/minimal-fix-and-tests.md) before editing files.

**Before you write code**
1. **Search for an existing mechanism.** Look for helpers, state, caches and error paths that already do this. Note the file and symbol you will reuse, or what you searched and why nothing fits.
2. **Justify the layer.** Name where the problem starts, where you will fix it, and why no shared location is better.
3. **State the reproduced behavior.** Record the input, the observed result and the expected result. If you could not reproduce it, say so.

1. Check `git log -n 5 -p` on any existing guard/filter/retry path before modifying it.
2. Write a 3–5 bullet **Invariant Ledger** and check all **6 reverse edges** before coding.
3. Fix at the **infection origin** — never patch downstream with parse-and-rewrite band-aids, speculative abstractions, or unasked refactors.
4. Enforce the **Stage 3 Diff-Bloat Circuit Breaker** (stop and trim if net prod diff doubles your plan or exceeds budget, or net test diff exceeds `~90–120` lines).
5. Add deterministic tests in the **single owning test file**:
   - Prove Red before fix and Green after fix; confirm reverting any new branch fails an assertion.
   - Zero `sleep` waits; never weaken, skip, or delete existing assertions.
6. Commit cleanly with zero secrets or local home paths, and respect the repository's `ai_policy:` (never advise deleting or stripping existing AI trailers).

### Stage 3: Zero-Token Hard Floor (`no-slop-pr check`)

For `oss-pr`, set the diff budget with `check --tier L1|L2`. L1 (default) allows `<= 35` net and `<= 65` added production lines; L2 allows `<= 70` net and `<= 110` added. Stricter repo caps still apply. Default line caps are advisory (`budget.enforce: warn`); explicit caps or `budget.enforce: block` still fail the check unless the user approves `check --budget-exempt "<reason>"` (line caps only; never bypasses secret, path, trailer, doc, binary, or zero-prod errors).

Run the deterministic floor first so no agent tokens are spent on a diff that fails objective checks:

```sh
no-slop-pr check --base origin/main
# Include PR body / AI disclosure verification when you have a draft description:
no-slop-pr check --base origin/main --ai-used yes --pr-body-file pr-body.md
# Opt-in reverse test reproduction check (when the user approves running PR branch code):
no-slop-pr check --base origin/main --kind fix --verify-repro --repro-test-cmd "pytest -q"
```

- **Respect `ai_policy:`**: read `ai_policy:` in `.no-slop-pr.yml` and any base-ref files flagged by `AI_POLICY_POINTER`. If `contribution: forbidden`, stop and tell the user. If `FORBIDDEN_AI_TRAILER` appears, report the policy conflict and let the user decide — never suggest removing, deleting, or stripping AI trailers. If `description: human_written`, provide a factual checklist and leave the prose description to the user. Report `AI_DISCLOSURE_FOUND` only as `"disclosure found in <location>"` (never claim policy satisfaction beyond that).
- **Reverse test reproduction (`--verify-repro`)**: `VERIFIED` means changed tests pass on head and fail on merge-base; `NOT_SENSITIVE` (exits `1` with `--kind fix`) means tests pass either way and should be strengthened; `INCONCLUSIVE` reports the reason (do not treat as proof); `SKIPPED` means no test or prod files changed (do not add a token test just to change the result). **Not a sandbox**: detached worktrees share `.git` and execute PR branch code — get user approval first (and prefer an isolated container/VM for untrusted PRs).
- Fix every reported error in code, tests, commit messages, or draft text, then re-run `check`.
- Never edit `.no-slop-pr.yml`, pass `--no-config`, or set `NO_SLOP_PR_SKIP=1` to silence gate failures.

### Stage 4: Cross-Model Review (`no-slop-pr review`)

Read [references/review-and-pr-rubric.md](references/review-and-pr-rubric.md) for the Premise-Collapse `DROP` breaker, subtraction-first review discipline, and PR rubric. Run an independent reviewer CLI from a different model family than the author model (`check` already ran in Stage 3, so pass `--skip-check`):

```sh
no-slop-pr review --skip-check --base origin/main --author-model <your-model-id>
# Optional context flags:
#   --pr-body-file pr-body.md --ai-used yes
#   --issue-url https://github.com/<owner>/<repo>/issues/<n> --issue-author <github-login>
#   --kind fix --verify-repro --allow-untrusted-exec   # only with explicit user approval; NOT a sandbox
```

- `SHIP` + verify pass (exit `0`): Ready for human sign-off and push.
- `FIX_FIRST` (exit `1`): Fix every finding, commit, and re-run both `check` and `review` on the actual final commit SHA (never estimate post-edit verdicts).
- `DROP` (exit `1`): Do not push or open the PR. Report the reason clearly.
- Exit `2`: Fix the usage or environment error (missing `--author-model`, dirty worktree, missing CLI, timeout, malformed JSON, or worktree mutation during review) and retry.

## Quick CLI Reference

| Command | When to run | Exit `0` | Exit `1` | Exit `2` |
| --- | --- | --- | --- | --- |
| `no-slop-pr run` | Full local Blueprint Bug-to-PR pipeline | `completed` (or `--dry-run`) | `dropped`, `failed`, or `escalated` (`130` on SIGINT) | Usage, config, git, intake, pipeline, or agent error |
| `no-slop-pr triage` | Before branching / coding | `GO` (guards pass) | `ISSUE_FIRST`, `DROP`, or policy block | Missing idea, bad flags, timeout, malformed JSON, mutation, config/git error |
| `no-slop-pr check` | After committing fix + tests | `PASS` | Gate `FAIL` (`130`/`143`/`129` on `SIGINT`/`SIGTERM`/`SIGHUP` with `--verify-repro`) | Usage, config, or git error |
| `no-slop-pr review` | After `check` passes, before `git push` | `SHIP` + verify pass | `FIX_FIRST`, `DROP`, or verify/check fail (`130`/`143`/`129` on signals with `--verify-repro`) | Missing `--author-model`, missing CLI, timeout, malformed JSON, mutation, error |
| `no-slop-pr verify` | Validating external review receipts | `PASS` | Gate `FAIL` | Usage, config, or git error |
| `no-slop-pr init` | Setting up `.no-slop-pr.yml`, hook, skill, or agent block | Success | Refused overwrite without `--force` | Usage, config, or git error |

> **Trust boundary:** `triage` and `review` outputs are self-declared by the model CLI and are not cryptographically attested. Treat `check` and the `run` harness guards (SHA-256 repro lock, protected paths, base-branch config lock) as the deterministic floor, and `triage`/`review` as skeptical judgment filters.
