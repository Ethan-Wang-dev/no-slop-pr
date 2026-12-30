# no-slop-pr

A lightweight, pre-push quality gate for developers using AI coding agents.

Most anti-slop tools help **maintainers** reject bad pull requests after they arrive. `no-slop-pr` sits on the **contributor side** — catching weak premises, diff bloat, weakened tests, flaky sleeps, and secret/attribution leaks **before** `git push` or `gh pr create`.

> **Status:** Early repository scaffold (v0.1 in design). Rules and replay benchmarks are being extracted from real-world open-source PR maintenance experience.

## Why

AI coding agents make it fast to open pull requests that *look* plausible and pass a superficial check, while quietly introducing unrelated refactors, rare niche fixes, weakened existing tests, or oversized diffs. That wastes maintainer attention and damages contributor reputation.

`no-slop-pr` focuses on one narrow job: **a deterministic final check before anything leaves your machine.**

## Planned Architecture

No new coding agent. No heavy orchestration server. One small CLI with two thin layers:

1. **`no-slop-pr check` (objective, zero-token, default)**
   Reads `git diff`, commits, and optional PR draft text directly:
   - Production / test / doc line-budget checks (configurable per repo)
   - Detection of deleted/weakened existing test assertions and `.skip` / `.only` additions
   - Flaky `sleep` / timing hacks in new test hunks
   - Local path, secret, and unwanted AI-trailer scans
   - Ready to run locally, in a `pre-push` hook, or in GitHub Actions

2. **`no-slop-pr verify` (optional, cross-review gate)**
   Validates a minimal independent-review receipt (written by the reviewer, not the author):
   - Exact `HEAD` SHA binding (any post-review edit invalidates the receipt)
   - Binary/tri-state verdict (`SHIP` | `FIX` | `DROP`) instead of inflated numeric scores
   - Distinct author vs. reviewer model check
   - Non-default precondition check to drop cold synthetic issues early

3. **Profiles (`.no-slop-pr.yml`) & Replay Eval (`eval/`)**
   - Built-in profiles: `oss-pr` (strict minimal diffs for upstream repos) and `internal-dev` (allows docs/slices/spec checks)
   - Anonymized replay dataset comparing gate ON vs. gate OFF against real merged and closed PR cases

## Non-Goals

- Replacing your coding agent, IDE, or issue tracker
- Auto-merging pull requests without human review
- Acting as an AI-authorship detector (the goal is signal and reliability, not banning AI)

## License

[MIT](LICENSE)
