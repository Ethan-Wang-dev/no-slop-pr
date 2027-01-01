
---
name: no-slop-pr
description: End-to-end workflow for shipping minimal, verified, zero-slop pull requests. Use when contributing a bug fix to an upstream open-source repository, fixing a local bug with deterministic fail-to-pass verification, proposing and implementing an approved feature, or proactively self-auditing your own repository for real bugs (races, silent failures, state leaks, edge-case crashes). Covers the standalone CLI gates (`triage --kind`, `check --tier`, `review`, `verify`, `init`) and the v0.6 Blueprint closed-loop runner (`no-slop-pr run`, with L1/L2 review auto-routing, five-dimension Angle B audit, zero-token pre-hydration, resumable budget stops, stuck diagnostics, declarative `ai_policy`, advisory default budgets, and opt-in `--verify-repro`).
---

# no-slop-pr: End-to-End Zero-Slop PR Workflow

Use this workflow from first bug hypothesis, issue intake, or feature idea through pre-push verification. It pairs two layers:

- **Judgment and engineering discipline**: this skill pack (`SKILL.md` + 8 reference playbooks, 9 files total), plus independent `triage` and cross-model `review`
- **Deterministic zero-token enforcement**: `check`, `verify`, and the `no-slop-pr run` Blueprint state machine (isolated worktree, SHA-256 locked reproduction tests, protected-path guards, bounded retry)

## Three Tracks, One Bar

1. **External OSS contribution (`--profile oss-pr`, `--mode contributor`)**: fix a self-discovered bug (`--brief`) or a third-party GitHub Issue (`--issue <url>`). Respect upstream intake rules, enforce the Issue Endorsement Gate, and keep diffs minimal.
2. **Maintainer self-audit (`--mode maintainer`)**: audit your own repository for unnoticed real bugs and turn them into lean, review-ready PRs. Outside-PR social friction is removed; reachability, user impact, and minimal-fix rigor are not.
3. **Local everyday bug fix (`--brief`, `--profile internal-dev`)**: run the same repro lock, origin-level fix, objective checks, and cross-model review on internal branches without `oss-pr` line-count caps.

**Features** follow a separate order on any track: `triage --kind feature` -> [feature Issue](references/feature-issue-sop.md) -> maintainer authorization -> [implementation playbook](references/feature-implementation-playbook.md) -> `check --tier feature` -> review.

> **First-class rule — `ZERO_SHIP_SUCCESS`:** Returning **zero PRs** because no candidate cleared triage or review is a win. Killing a synthetic, unreachable, or low-value idea before writing code protects long-term reviewer trust.

> **Human approval gate:** `no-slop-pr run` always stops locally with an unpushed feature branch, isolated worktree, and synthesized `pr-draft.md`. Never run `git push`, `gh issue create`, or `gh pr create` without explicit human review and approval.

## Reference Playbooks (Read Before Each Stage)

| Stage / Need | Reference File | What It Covers |
| --- | --- | --- |
| Judgment calls no checklist covers | [references/maintainer-first-principles.md](references/maintainer-first-principles.md) | 7 maintainer laws and a 30-second human check |
| Discovery & pre-code triage | [references/bug-discovery-and-triage.md](references/bug-discovery-and-triage.md) | 3-kind routing, caller-chain proof, 5-step risk tree, `B×R` matrix, 7-question kill-switch, L1/L2/L3 sizing, Issue Endorsement Gate, self-audit playbook |
| Fixing third-party GitHub Issues | [references/external-issue-playbook.md](references/external-issue-playbook.md) | 6-step intake: repo policy, collision triage, anti-claim-spam etiquette, `Fixes` vs `Relates to`, symptom-to-code bridging, `--issue-policy` |
| Proposing a feature | [references/feature-issue-sop.md](references/feature-issue-sop.md) | Pre-flight, 7 laws, failure contract, authorization gate, pre-publish gate |
| Building an approved feature | [references/feature-implementation-playbook.md](references/feature-implementation-playbook.md) | Alignment card, reuse vs isolate, slicing, fail-closed table, live smoke and redaction, PR template, re-check gate |
| Pre-coding shift-left guardrails | [references/author-antipatterns.md](references/author-antipatterns.md) | 3-question rule-promotion gate + 10 active prevention rules |
| Minimal fix & deterministic tests | [references/minimal-fix-and-tests.md](references/minimal-fix-and-tests.md) | Infection-origin fixes, Invariant Ledger, 6 reverse edges, diff-bloat breaker, immutable tests, zero-`sleep` concurrency, fail-to-pass lock |
| Review, PR rubric & bug Issues | [references/review-and-pr-rubric.md](references/review-and-pr-rubric.md) | `DROP` breaker, Angle A + Angle B, 5-dimension rubric and pass bars, Blocker vs Nit, controversy banner, bug Issue SOP, stuck diagnostics, receipt verification |

## Execution Path A — Blueprint Closed-Loop Runner (`no-slop-pr run`)

Use `no-slop-pr run` when the CLI should orchestrate the full loop in an isolated off-repo worktree and stop before `git push`:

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

**Setup and safety**

- **Pre-hydration**: `run` extracts relevant code from `base_sha` by AST and symbol matching before any LLM call, at zero token cost. Cap it with `--hydrate-max-bytes N` (default: config value or `25000`) or disable it with `--no-hydrate`.
- **Worktree setup**: use `--setup-cmd "CMD"` when the worktree requires bootstrapping. Sensitive env vars are stripped on `untrusted` runs.
- **Repro-First Red lock**: the harness proves `repro_command` exits non-zero on the unmodified base, then SHA-256 locks the reproduction files. Pass `--repro-file <path>` if an explicit `--repro-cmd` does not name a file directly. Tampering during Fix rounds is rejected unless `--allow-repro-edit` is passed.
- **Untrusted issue safety**: `--issue` inputs are stripped of invisible/bidi controls and HTML/Markdown comments, wrapped in `<untrusted_issue_data>`, and held to `run.protected_paths`. `COLD_PATH_PRECONDITIONS` is lifted only under `--issue-policy` (`require-endorsement` | `always-strict` | `trust-issue`) or explicit `--confirmed-issue`.

**Agents and review**

- **Agent roles**: `--triage-agent` defaults to `--reviewer-agent` and **requires read-only local repo access** to trace callers on `HEAD`. `--reviewer-agent` can be diff-only or tool-less; in that case pass a separate `--triage-agent`.
- **Model heterogeneity**: `--coder-model` and `--reviewer-model` must come from distinct model families unless `--allow-same-model` is passed explicitly for local debugging.
- **Review lane**: keep `--review-lane auto` unless the user asks otherwise. It uses `fast` for L1 and `dual` for L2. Large diffs, 3 or more production files, and high-risk paths such as `auth`, `crypto`, or `migration` upgrade to L2.
- **Angle B**: `dual` adds an independent strict-maintainer audit with 4 hard vetoes and a 5-dimension score that Python sums. `DROP` aborts the run; `FIX_FIRST` triggers a retry. Select the auditor with `--angle-b-agent`, `--angle-b-cmd`, or `--angle-b-model`. Pass bars are in the [rubric](references/review-and-pr-rubric.md#100-point-angle-b-rubric).

**Stops and outputs**

- **Retry escalation**: from Round 2, `--coder-retry-agent`, `--coder-retry-cmd`, and `--coder-retry-model` select a different coder.
- **Stuck diagnostics**: when `max_rounds` is exhausted, the run writes `stuck-diagnostic.json` and `stuck-diagnostic.md` next to `escalation-summary.md`, with no LLM call. Read the `route` (`direction_divergence`, `complexity_stuck`, or `rule_false_positive`) [before retrying](references/review-and-pr-rubric.md#7-stuck-diagnostic-package).
- **Controversy banner**: if `pr-draft.md` opens with one, show it to the user and do not summarize the run as clean.
- **Budget stops**: `--max-tokens N` and `--max-cost-usd X` stop the run with `BUDGET_EXCEEDED` and exit `1`. Resuming with the same budget makes no new LLM calls. Ask the user before raising a limit or passing `--no-max-cost-usd`.
- **Usage ledger**: never copy content below `<!-- LOCAL-ONLY WORKSPACE FOOTER ... -->` in `pr-draft.md` into a GitHub PR body.

## Execution Path B — Standalone 4-Stage CLI Loop

Use the standalone commands when driving edits interactively inside your own coding agent session.

### Stage 1: Discover & Triage (Before Branching or Writing Code)

Read [references/bug-discovery-and-triage.md](references/bug-discovery-and-triage.md), plus [references/external-issue-playbook.md](references/external-issue-playbook.md) for a third-party issue.

1. Read repository guidance (`CONTRIBUTING.md`, `AGENTS.md`, PR templates) and inspect recent merged and closed PRs.
2. For a bug, trace an **outermost-entrypoint-to-sink caller chain** on live `main` before proposing any fix. Never guess reachability.
3. Run triage with the kind that matches where the idea came from:
   ```sh
   # Self-discovered bug (default kind: self_found)
   no-slop-pr triage --mode contributor --idea "<concise bug hypothesis and caller path>"
   # Auditing your own repository
   no-slop-pr triage --mode maintainer --idea "<concise bug hypothesis and caller path>"
   # Bug reported by a real user
   no-slop-pr triage --kind user_bug --issue-url https://github.com/<owner>/<repo>/issues/<n> \
     --idea "<reported symptom and caller path>"
   # New capability (always issue-first)
   no-slop-pr triage --kind feature --idea "<capability, current gap, proposed shape>"
   ```
4. Respect the verdict:
   - `DROP` (exit `1`): stop immediately. Do not open a branch or write code.
   - `ISSUE_FIRST` (exit `1`): align on an Issue first. Use the [feature Issue SOP](references/feature-issue-sop.md) for features and the [bug Issue checklist](references/review-and-pr-rubric.md#5-high-signal-bug-issue-checklist) for everything else.
   - `GO` (exit `0`): proceed to Stage 2 with a frozen minimal diff budget.

### Stage 2: Minimal Fix & Honest Deterministic Tests

Read [references/author-antipatterns.md](references/author-antipatterns.md) and [references/minimal-fix-and-tests.md](references/minimal-fix-and-tests.md) before editing files. For an authorized feature, follow the [implementation playbook](references/feature-implementation-playbook.md) instead of the bug-fix line budgets below.

**Before you write code**

- **Search for an existing mechanism.** Look for helpers, state, caches, and error paths that already do this. Note the file and symbol you will reuse, or what you searched and why nothing fits.
- **Justify the layer.** Name where the problem starts, where you will fix it, and why no shared location is better.
- **State the reproduced behavior.** Record the input, the observed result, and the expected result. If you could not reproduce it, say so.

**While you write code**

1. Check `git log -n 5 -p` on any existing guard, filter, or retry path before modifying it.
2. Write a 3–5 bullet **Invariant Ledger** and check all **6 reverse edges** before coding.
3. Fix at the **infection origin**. No downstream parse-and-rewrite band-aids, speculative abstractions, or unasked refactors.
4. Enforce the **Diff-Bloat Circuit Breaker**: stop and trim if the net production diff doubles your plan or exceeds budget, or the net test diff exceeds `~90–120` lines.
5. Add deterministic tests in the **single owning test file**:
   - Prove Red before the fix and Green after it; confirm that reverting any new branch fails an assertion.
   - Zero `sleep` waits; never weaken, skip, or delete existing assertions.
6. Commit cleanly with zero secrets or local home paths, and respect the repository's `ai_policy:` (never advise deleting or stripping existing AI trailers).

### Stage 3: Zero-Token Hard Floor (`no-slop-pr check`)

Run the deterministic floor first so no agent tokens are spent on a diff that fails objective checks:

```sh
no-slop-pr check --base origin/main                  # L1 is the default tier
no-slop-pr check --tier L2 --base origin/main
no-slop-pr check --tier feature --base origin/main   # authorized features only
# Include PR body / AI disclosure verification when you have a draft description:
no-slop-pr check --base origin/main --ai-used yes --pr-body-file pr-body.md
# Opt-in reverse test reproduction check (when the user approves running PR branch code):
no-slop-pr check --base origin/main --kind fix --verify-repro --repro-test-cmd "pytest -q"
```

For `oss-pr`, `--tier` sets the diff budget:

| `--tier` | Net prod lines | Added prod lines | Notes |
| --- | ---: | ---: | --- |
| `L1` (default) | 35 | 65 | Localized origin fix |
| `L2` | 70 | 110 | Focused cross-file fix |
| `feature` | 400 | 600 | Also 400 net / 600 added test lines; `allow_doc_changes=True`, `require_prod_files=True`, `warn_prod_net_lines=400` |

- **`L3` is not a tier value** and is rejected. It is a triage classification that leads to an Issue.
- **Enforcement**: default line caps are advisory (`budget.enforce: warn`). Stricter explicit repo caps still apply, and explicit caps or `budget.enforce: block` fail the check unless the user approves `check --budget-exempt "<reason>"`. That exemption covers line caps only; it never bypasses secret, path, trailer, doc, binary, or zero-prod errors.
- **Changesets**: `.changeset/*.md` files are classified as `meta`, so they count toward no budget and never raise `UNALLOWED_DOC_CHANGES`. `README.md` in that directory (any letter case) is not exempt.
- **Respect `ai_policy:`**: read `ai_policy:` in `.no-slop-pr.yml` and any base-ref files flagged by `AI_POLICY_POINTER`.
  - `contribution: forbidden`: stop and tell the user.
  - `FORBIDDEN_AI_TRAILER`: report the policy conflict and let the user decide. Never suggest removing, deleting, or stripping AI trailers.
  - `description: human_written`: provide a factual checklist and leave the prose description to the user.
  - `AI_DISCLOSURE_FOUND`: report only `"disclosure found in <location>"`, and never claim policy satisfaction beyond that.
- **Reverse test reproduction (`--verify-repro`)**:
  - `VERIFIED`: changed tests pass on head and fail on merge-base.
  - `NOT_SENSITIVE` (exits `1` with `--kind fix`): tests pass either way and should be strengthened.
  - `INCONCLUSIVE`: reports the reason; do not treat it as proof.
  - `SKIPPED`: no test or prod files changed; do not add a token test just to change the result.
  - **Not a sandbox**: detached worktrees share `.git` and execute PR branch code. Get user approval first, and prefer an isolated container or VM for untrusted PRs.
- Fix every reported error in code, tests, commit messages, or draft text, then re-run `check`.
- Never edit `.no-slop-pr.yml`, pass `--no-config`, or set `NO_SLOP_PR_SKIP=1` to silence gate failures.

### Stage 4: Cross-Model Review (`no-slop-pr review`)

Read [references/review-and-pr-rubric.md](references/review-and-pr-rubric.md). Run an independent reviewer CLI from a different model family than the author model (`check` already ran in Stage 3, so pass `--skip-check`):

```sh
no-slop-pr review --skip-check --base origin/main --author-model <your-model-id>
# Optional context flags:
#   --pr-body-file pr-body.md --ai-used yes
#   --issue-url https://github.com/<owner>/<repo>/issues/<n> --issue-author <github-login>
#   --kind fix --verify-repro --allow-untrusted-exec   # only with explicit user approval; NOT a sandbox
```

- `SHIP` + verify pass (exit `0`): ready for human sign-off and push.
- `FIX_FIRST` (exit `1`): fix every `blocker` finding, commit, and re-run both `check` and `review` on the actual final commit SHA. Findings printed with `[nit]` are optional and never cause this verdict.
- `DROP` (exit `1`): do not push or open the PR. Report the reason clearly.
- Exit `2`: fix the usage or environment error (missing `--author-model`, dirty worktree, missing CLI, timeout, malformed JSON, or worktree mutation during review) and retry.

## Quick CLI Reference

| Command | When to run | Exit `0` | Exit `1` | Exit `2` |
| --- | --- | --- | --- | --- |
| `no-slop-pr run` | Full local Blueprint Bug-to-PR pipeline | `completed` (or `--dry-run`) | `dropped`, `failed`, or `escalated` (`130` on SIGINT) | Usage, config, git, intake, pipeline, or agent error |
| `no-slop-pr triage` | Before branching / coding | `GO` (guards pass) | `ISSUE_FIRST`, `DROP`, or policy block | Missing idea, bad flags, timeout, malformed JSON, mutation, config/git error |
| `no-slop-pr check` | After committing code + tests | `PASS` | Gate `FAIL` (`130`/`143`/`129` on `SIGINT`/`SIGTERM`/`SIGHUP` with `--verify-repro`) | Usage, config, or git error |
| `no-slop-pr review` | After `check` passes, before `git push` | `SHIP` + verify pass | `FIX_FIRST`, `DROP`, or verify/check fail (`130`/`143`/`129` on signals with `--verify-repro`) | Missing `--author-model`, missing CLI, timeout, malformed JSON, mutation, error |
| `no-slop-pr verify` | Validating external review receipts ([fields and config](references/review-and-pr-rubric.md#8-receipt-verification-no-slop-pr-verify)) | `PASS` | Gate `FAIL` | Usage, config, or git error |
| `no-slop-pr init` | Setting up `.no-slop-pr.yml`, hook, skill, or agent block | Success | Refused overwrite without `--force` | Usage, config, or git error |

> **Trust boundary:** `triage` and `review` outputs are self-declared by the model CLI and are not cryptographically attested. Treat `check` and the `run` harness guards (SHA-256 repro lock, protected paths, base-branch config lock) as the deterministic floor, and `triage`/`review` as skeptical judgment filters.
