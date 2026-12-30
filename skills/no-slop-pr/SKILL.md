---
name: no-slop-pr
description: End-to-end workflow for shipping minimal, verified, zero-slop pull requests. Use when contributing a bug fix to an upstream open-source repository OR when a maintainer wants to proactively audit their own repository to uncover real bugs (races, silent failures, state leaks, edge-case crashes) and turn them into clean, review-ready PRs. Covers pre-code triage (`no-slop-pr triage`), minimal origin-level fixes with deterministic tests, zero-token checks (`no-slop-pr check`), and cross-model review (`no-slop-pr review`).
---

# no-slop-pr: End-to-End Zero-Slop PR Workflow

Use this workflow from first bug hypothesis through pre-push verification. It combines two layers:

- **Agent judgment & discipline** (this Skill + `no-slop-pr triage` + `no-slop-pr review`)
- **Deterministic zero-token floor** (`no-slop-pr check` + `no-slop-pr verify`)

## Two Modes, One Standard

1. **Contributor mode (`--mode contributor`)**: You are proposing a bug fix to an upstream repository you do not maintain. Respect upstream conventions, keep diffs minimal (`L1` <= 35 net prod lines whenever possible), and open an issue first for large or contract-changing work.
2. **Maintainer self-audit mode (`--mode maintainer`)**: You are proactively auditing your own repository to uncover real bugs you have not noticed yet (async races, silent failures, resource/state leaks, boundary crashes) and generate clean, review-ready PRs. Outside-PR friction is removed, while reachability, real user impact, and minimal-fix rigor stay identical.

> **First-class rule — `ZERO_SHIP_SUCCESS`:** Returning **zero PRs** after an audit or bug hunt because no candidate cleared triage is a win. Killing a synthetic, unreachable, or low-value idea before writing code saves both engineering time and reviewer attention.

## The 4-Stage Pipeline

### Stage 1: Discover & Triage (Before Branching or Writing Code)

Read `references/bug-discovery-and-triage.md` before hunting or triaging.

1. Read repository guidance (`CONTRIBUTING.md`, `AGENTS.md`, PR templates) and scan recent merged vs. closed PRs to calibrate what belongs in the codebase.
2. Trace an **outermost-entrypoint-to-sink caller chain** on live `main` before proposing any fix. Never guess reachability.
3. Run the pre-code 7-question kill-switch via the CLI:
   ```sh
   no-slop-pr triage --mode contributor --idea "<concise bug hypothesis and caller path>"
   # Or for auditing your own repository:
   no-slop-pr triage --mode maintainer --idea "<concise bug hypothesis and caller path>"
   # Add --issue-url https://github.com/<owner>/<repo>/issues/<n> when backed by a user issue
   ```
4. Respect the verdict:
   - `DROP` (exit `1`): Stop immediately. Do not open a branch or write code.
   - `ISSUE_FIRST` (exit `1`): Open or discuss an issue first (required for `L3` scope, public contract changes, or >1 chained niche precondition without a user issue).
   - `GO` (exit `0`): Proceed to Stage 2 with the minimal fix plan.

### Stage 2: Minimal Fix & Honest Deterministic Tests

Read `references/minimal-fix-and-tests.md` before editing files.

1. Write a 3-5 bullet **Invariant Ledger** and run the **6 reverse-edge checks** before coding.
2. Fix at the **infection origin** — never patch downstream with parse-and-rewrite band-aids, speculative abstractions, or unasked refactors.
3. Add deterministic tests in the **single owning test file**:
   - Prove the test fails before your fix and passes after it.
   - Zero `sleep` waits; never weaken, skip, or delete existing assertions.
4. Commit cleanly with no AI trailers, secrets, or local machine paths.

### Stage 3: Zero-Token Hard Floor (`no-slop-pr check`)

Run the deterministic floor first so no agent tokens are spent on a diff that fails objective checks:

```sh
no-slop-pr check --base origin/main
# Include PR draft scanning when you have a draft description:
no-slop-pr check --base origin/main --draft pr-body.md
```

- Fix every reported error in code, tests, commit messages, or draft text, then re-run `check`.
- Never edit `.no-slop-pr.yml`, pass `--no-config`, or set `NO_SLOP_PR_SKIP=1` to silence gate failures.

### Stage 4: Cross-Model Review (`no-slop-pr review`)

Run an independent reviewer CLI from a different model family than the author model (`check` already ran in Stage 3, so pass `--skip-check`):

```sh
no-slop-pr review --skip-check --base origin/main --author-model <your-model-id>
# Optional context flags:
#   --pr-body pr-body.md
#   --issue-url https://github.com/<owner>/<repo>/issues/<n> --issue-author <github-login>
```

- `SHIP` + verify pass (exit `0`): Ready to push and open the PR.
- `FIX_FIRST` (exit `1`): Fix every finding, commit, and re-run both `check` and `review`.
- `DROP` (exit `1`): Do not push or open the PR. Report the reason clearly to the user.
- Exit `2`: Fix the usage/environment error (missing `--author-model`, dirty worktree, missing CLI, timeout, or worktree mutation during review) and retry.

## Quick CLI Reference

| Command | When to run | Exit `0` | Exit `1` | Exit `2` |
| --- | --- | --- | --- | --- |
| `no-slop-pr triage` | Before branching / coding | `GO` (guards pass) | `ISSUE_FIRST`, `DROP`, or policy block | Missing idea, bad flags, timeout, malformed JSON, mutation, config/git error |
| `no-slop-pr check` | After committing fix + tests | `PASS` | Gate `FAIL` | Usage, config, or git error |
| `no-slop-pr review` | After `check` passes, before `git push` | `SHIP` + verify pass | `FIX_FIRST`, `DROP`, or verify/check fail | Missing `--author-model`, missing CLI, timeout, malformed JSON, mutation, error |
| `no-slop-pr verify` | Validating external review receipts | `PASS` | Gate `FAIL` | Usage, config, or git error |
| `no-slop-pr init` | Setting up `.no-slop-pr.yml`, hook, skill, or agent block | Success | Refused overwrite without `--force` | Usage, config, or git error |

> **Trust boundary:** `triage` and `review` outputs are self-declared by the model CLI and are not cryptographically attested. Treat `check` as the deterministic floor and `triage`/`review` as skeptical judgment filters.
