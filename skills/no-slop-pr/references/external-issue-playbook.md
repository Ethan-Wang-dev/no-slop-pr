# External User Issue Playbook (Turning Third-Party Issues into High-Signal PRs)

When fixing an open GitHub Issue filed by another user (rather than a self-discovered bug), the failure modes differ: the reporter usually describes symptoms without a verified code-level root cause, omits logs, appends wish-list feature requests, or opens an issue on a repository that restricts unsolicited external PRs.

Use this 6-step playbook alongside [bug-discovery-and-triage.md](bug-discovery-and-triage.md) before writing code or running `no-slop-pr run --issue <url>`.

## Step 1 — Check Repository Intake Policy First (Hard Gate)

Before investing effort in any third-party issue, check how the target repository handles unsolicited external PRs on open issues (read `CONTRIBUTING.md`, `AGENTS.md`, and inspect the last 20–50 merged and closed external PRs):

- **Direct bug-fix PRs welcome on open issues**: proceed to Step 2.
- **Triage / label / `help wanted` gated** (repositories that routinely close drive-by PRs on others' issues unless labeled `help wanted` or explicitly invited by a maintainer): skip unless a maintainer explicitly invites an external PR on that thread.

## Step 2 — Multi-Signal Triage: Real Bug, Unclaimed, Not By-Design

Never rely on a single heuristic (such as checking only whether the issue author has prior PRs — an author with zero PRs can still have a maintainer or internal bot already working the fix, while a frequent contributor often reports bugs they do not intend to patch). Check ALL four signals:

1. **Active work & collision check**: inspect `assignees`, recent comments, linked branches and PRs (`gh pr list --state all --search <issue-num>`), and whether another contributor recently referenced an open branch.
2. **Triage labels & maintainer intent**: check for `wontfix`, `by-design`, `duplicate`, `needs-repro`, `blocked`, or maintainer replies narrowing or rejecting the report.
3. **Module `git log` sanity check**: inspect recent commits in the suspect files so you do not "fix" an intentional guard or recent design decision the reporter misunderstood.
4. **5-Step Risk Tree & Endorsement Check**: run [bug-discovery-and-triage.md](bug-discovery-and-triage.md) to verify the underlying defect is reachable on live `main` and worth the maintenance tax. Remember that unendorsed public issues can themselves be synthetic or AI-scanned cold paths.

## Step 3 — Communication & Claiming Etiquette (Zero Claim-Spam, Zero Snipe-Leak)

- **Never post empty claim comments** (`"Can I work on this?"`, `"Please assign me"`, `"I'd like to take a crack at this"`). Squatting comments add notification noise without engineering substance, and abandoned claims erode maintainer trust.
- **Unambiguous small bug on high-velocity / contested repos**: do not dump the exact `file:line` root cause in a public comment before your PR is ready — automated scrapers ignore claim notes and can race the fix in minutes. Instead, verify locally and claim via the finished PR itself (*silent assignment via PR*).
- **Genuine A/B design ambiguity, missing repro/logs, or collaborative repos welcoming alignment**: once you have locally verified a solid direction, post one concise, substance-first comment (high-level cause + proposed direction without pasting full patch code), wait for alignment, and follow through promptly (never ghost).

## Step 4 — Keyword Hygiene: `Fixes` vs. `Relates to`

GitHub auto-closes the linked issue on merge when a PR uses `Fixes #N`, `Closes #N`, or `Resolves #N`.

- Use **`Fixes #N` / `Closes #N`** ONLY when your patch is proven to resolve the reporter's core scenario completely.
- Use **`Relates to #N` / `Partially addresses #N`** when the original issue omits critical logs, has multiple plausible causes, or is a broader tracking issue your PR only partially resolves.
- **Exception when repository CI mandates `Fixes #N`**: keep the required linking keyword, but explicitly state in the PR body which exact root-cause path is verified and fixed, and which unlogged conditions remain for the reporter to confirm.

## Step 5 — Strict Scope Discipline (Fix the Root Cause, Ignore Wish-Lists)

Third-party bug reports frequently end with extra convenience requests (for example, *"Can you also add a CLI flag or UI button to clean up stale state?"*).

- Fix the underlying defect cleanly so bad state stops occurring.
- Do **not** bundle unrequested UI buttons, CLI commands, migrations, or broad refactors into a bug-fix PR unless a maintainer explicitly asked for them.

## Step 6 — Root-Cause Bridging & Verification Honesty in the PR

Because a third-party issue rarely includes an accurate code-level root cause, **your PR body must supply the missing causal bridge** while staying concise:

1. **Symptom -> Code bridge**: map the reporter's observed symptoms and diagnostic clues (error strings, persisted fields, UI/CLI state) directly to the exact `file:line` code path and state transition that causes them.
2. **Objective, respectful tone**: if the reporter guessed the wrong root cause, state the observed source behavior neutrally without talking down to or arguing with the reporter.
3. **Honest evidence boundary**: never claim to have seen logs or traces the reporter omitted. Clearly separate what was proven locally (repro test, zero-mock run, OS/runtime) from what relies on the reporter's environment.

## Wiring into `no-slop-pr run --issue` & `--issue-policy`

When running the v0.5.0 Blueprint pipeline against a GitHub Issue (`run --issue` fetches the latest comments, respects `ai_policy:`, supports `--review-lane auto|fast|dual`, strips sensitive env vars before `--setup-cmd` on `untrusted` runs, and stops cleanly on `--max-tokens` / `--max-cost-usd` with `BUDGET_EXCEEDED`):

```sh
no-slop-pr run --issue https://github.com/<owner>/<repo>/issues/<n> \
  --profile oss-pr --mode contributor \
  --coder-agent codex --coder-model <coder-model> \
  --reviewer-agent claude --reviewer-model <reviewer-model>
```

`no-slop-pr run` automatically applies four deterministic safeguards for `--issue` inputs:

1. **Unconditional untrusted framing & sanitization**: strips invisible/bidi/tag Unicode controls and HTML/Markdown comments fail-closed, wraps issue text inside `<untrusted_issue_data>`, and separates trusted repository contracts (`CONTRIBUTING.md`, `AGENTS.md`, PR templates) read from local disk.
2. **Issue Endorsement Gate (`--issue-policy` / `run.issue_policy`)**:
   - `require-endorsement` (default for `oss-pr`): checks GitHub `author_association` across the issue and fetched comments for `OWNER`, `MEMBER`, or `COLLABORATOR`. Unendorsed external issues do **not** lift `COLD_PATH_PRECONDITIONS` unless you explicitly vouch with `--confirmed-issue`.
   - `always-strict`: never lifts `COLD_PATH_PRECONDITIONS` from an issue URL alone (only `--confirmed-issue` overrides).
   - `trust-issue` (default for `internal-dev`): lifts `COLD_PATH_PRECONDITIONS` for any linked issue.
3. **Untrusted protected-path guard (`run.protected_paths`)**: blocks any modification to CI workflows, git hooks, `.no-slop-pr.yml`, `.mcp.json`, or agent config files (`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `.claude/`, `.codex/`, `.gemini/`, `.cursor/`) during Repro, Fix, and commit stages.
4. **Local stop before push**: writes `pr-draft.md` and preserves the isolated worktree so you can apply Step 4 (`Fixes` vs `Relates to`) and Step 6 (symptom-to-code bridge and honest testing scope) before pushing or opening the PR.
