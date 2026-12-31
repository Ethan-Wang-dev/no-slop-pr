# Changelog

Notable changes to `no-slop-pr`.

## v0.5.0

This release adds a declarative AI policy (`ai_policy:`), advisory default line
budgets (`budget.enforce`), and an opt-in reverse reproduction check
(`--verify-repro`) that verifies changed tests actually fail without the
production change.

**Two defaults are less strict than in v0.4.1.** Read the next section before
upgrading a CI gate.

### Behavior Changes & Migration

These notes apply to upgrades from `v0.4.1` to `v0.5.0`.

#### 1. AI trailers no longer block by default

`v0.4.1` blocked AI commit trailers by default. `v0.5.0` defaults to
`ai_policy.trailer: notice`, which emits `AI_TRAILER_PRESENT` as a warning when
`contribution` and `disclosure` are unspecified.

To restore blocking:

```yaml
ai_policy:
  trailer: deny
```

Resolution precedence (first match wins):

1. Explicit `ai_policy.trailer`
2. Explicit `checks.block_ai_trailers: false` -> `allow`
3. Explicit `checks.block_ai_trailers: true` -> `deny`
4. Default -> `notice`

An explicit `checks.block_ai_trailers: true` therefore continues blocking unless
you also set `ai_policy.trailer`. Copying `trailer: notice` from the example
config overrides it.

Note: combining `ai_policy.trailer: deny` (or explicit
`checks.block_ai_trailers: true`) with `ai_policy.location: commit_trailer` is a
configuration conflict and exits `2`.

#### 2. Default line budgets are advisory (explicit caps keep blocking)

Under the default `oss-pr` config, exceeding the four line caps now emits
warnings (exit `0`) plus a `BUDGET_ADVISORY_DEFAULT` notice:

- `PROD_NET_BUDGET_EXCEEDED`
- `PROD_ADDED_BUDGET_EXCEEDED`
- `TEST_NET_BUDGET_EXCEEDED`
- `TEST_ADDED_BUDGET_EXCEEDED`

To restore blocking for all four caps:

```yaml
budget:
  enforce: block
```

**Explicit-key provenance**: any line cap explicitly written in your existing
`.no-slop-pr.yml` (for example `max_prod_net_lines: 35`) keeps blocking for that
key automatically. Caps you did not write stay advisory. Setting an explicit
`budget.enforce: warn` makes all four caps advisory, including explicit ones.

`BINARY_FILES_IN_DIFF`, `ZERO_PROD_FILES`, and `UNALLOWED_DOC_CHANGES` are not
governed by `budget.enforce` and keep their existing severity.

#### 3. Upgrade v0.4.1 binaries before committing new config sections

`v0.4.1` binaries reject unknown sections and keys (`ai_policy:`,
`repro_verify:`, `budget.enforce`) with exit `2`.

1. Upgrade local git hooks and CI runners to `v0.5.0` first.
2. Then commit the new settings to `.no-slop-pr.yml`.

#### 4. `--verify-repro` / `--allow-untrusted-exec` is not a sandbox

`--verify-repro` executes test/build/setup commands from the base ref (or CLI
flags) against code from the PR branch inside off-repo detached worktrees that
**share the repository's `.git` directory**.

- `review --verify-repro` requires explicit `--allow-untrusted-exec` and refuses
  `--config` pointing inside the repository (exit `2` before running any command
  or agent).
- `--allow-untrusted-exec` acknowledges execution risk; it adds no OS sandbox.
  Run untrusted PR code only inside an isolated container or VM.
- Known limitations: process-group cleanup is POSIX-only; a grandchild calling
  `setsid()` escapes the process group; a background process holding stdout or
  stderr open blocks until `timeout_sec` (`INCONCLUSIVE (timeout)`).

#### 5. `commands/run.py` bare `--resume` fix for `max_cost_usd` / `max_tokens`

A second bare `no-slop-pr run --resume <state-dir>` no longer re-inherits
`run.max_cost_usd` or `run.max_tokens` from `.no-slop-pr.yml` after an earlier
resume explicitly persisted `null` (via `--no-max-cost-usd` or `--max-tokens`).

### Command and output notes

- `verify` does not accept `--budget-exempt` (`check`-only) or `--verify-repro`
  (`check` and `review` only).
- `check --pr-body-file` scans the PR body file for secrets, local home paths,
  `extra_blocked_patterns`, and (under `ai_policy.trailer: deny`) AI footers.
  `review --pr-body` parses the PR body for disclosure verification without
  newly blocking on PR-body AI footers under legacy
  `checks.block_ai_trailers: true`.
- Signal exit codes when `--verify-repro` is interrupted: `130` (`SIGINT`),
  `143` (`SIGTERM`), and `129` (`SIGHUP`, unless already ignored such as under
  `nohup`).
- JSON output adds `"notice"` severity (`notice_count`, `notices`, `budget`,
  `ai_policy`, `repro_verify`). All JSON changes are additive.

### Added

- **Declarative AI policy (`ai_policy:`)**: `contribution`, `disclosure`,
  `location`, `description`, `marker`, and `trailer` keys in `.no-slop-pr.yml`.
  - `check` and `review` accept `--ai-used yes|no` and `--pr-body-file` (on
    `check`, disclosure parsing falls back to `--draft`; on `review`,
    `--pr-body-file` aliases `--pr-body` / `--draft`).
  - Findings: `AI_TRAILER_PRESENT`, `FORBIDDEN_AI_TRAILER`,
    `AI_CONTRIBUTION_FORBIDDEN`, `AI_DISCLOSURE_MISSING`,
    `AI_DISCLOSURE_UNVERIFIED`, `AI_DISCLOSURE_FOUND` (reports
    `"disclosure found in <location>"` only), `AI_USE_CONTRADICTION`, and
    `AI_POLICY_POINTER` (`path:line` on base ref without quoting text).
- **AI policy integration in `run`**:
  - `ai_policy.contribution: forbidden` exits `1` before creating any state dir,
    branch, worktree, or calling any agent (including `--dry-run` and
    `--resume`).
  - `ai_policy.description: human_written` switches `pr-draft.md` to a factual
    checklist omitting `coder_summary`.
  - Required disclosure is listed as a human action in `pr-draft.md`; `run`
    never writes AI trailers and treats disclosure as non-blocking inside its
    internal gate.
- **Advisory budget controls**: `budget.enforce: warn|block` and
  `check --budget-exempt "<reason>"` (collapses whitespace/control chars to one
  line <= 200 chars; blank exits `2`; downgrades blocking line caps to warnings
  with `BUDGET_EXEMPTED` without affecting secret, local-path, trailer, doc,
  binary, or zero-prod errors).
- **Reverse test reproduction (`repro_verify:` + `--verify-repro`)**:
  - Opt-in dual detached worktree verification (`H` at head, `B1` at merge-base
    with head's changed test/support files overlaid and SHA-256 locked).
  - Flags on `check` and `review`: `--verify-repro`,
    `--kind fix|feature|refactor|other`, `--repro-setup-cmd`,
    `--repro-build-cmd`, `--repro-test-cmd`, `--repro-junit-path`,
    `--repro-workdir DIR`. `review` additionally requires
    `--allow-untrusted-exec`.
  - Verdicts: `VERIFIED` (`REPRO_VERIFIED`), `NOT_SENSITIVE`
    (`REPRO_NOT_SENSITIVE` error with `--kind fix`, warning otherwise),
    `INCONCLUSIVE` (`REPRO_INCONCLUSIVE`), and `SKIPPED` (`REPRO_SKIPPED`).
  - Raw test stdout/stderr is never injected into reviewer prompts, receipts, or
    JSON output (redacted truncated tails go to stderr only).
- **Reporting**: `"notice"` severity (`NOTICES:` section in human output when
  non-empty) and additive JSON keys (`notice_count`, `notices`, `budget`,
  `ai_policy`, `repro_verify`).

### Changed

- Default AI trailer handling and default line budgets are now advisory as
  described in **Behavior Changes & Migration**.
- Pure-rename-only production diffs no longer trigger `ZERO_PROD_FILES`.
- `budget` JSON reports `prod`, `test`, `generated` ("of which" overlapping view
  still counted in prod/test totals), `pure_renames`, `exempt_reason`, and
  `exempt_applied`.
- The deterministic `eval/` regression and contract suite expanded from 34 to 44
  cases (13 static, 6 receipt, 9 clean with 0 false positives, 8 known misses,
  and 8 v0.5.0 evidence/repro cases).

### Fixed

- Fixed second bare `no-slop-pr run --resume <state-dir>` re-inheriting
  `run.max_cost_usd` or `run.max_tokens` from config after an earlier resume
  explicitly cleared it to `null`.

### Unchanged

- Python `>=3.10` with zero third-party runtime dependencies.
- `run:` retains strictly 9 keys (`RunPolicy` unchanged).
- Strict 3-layer acyclic DAG architecture (`Layer 2 -> Layer 1 -> Layer 0`).

## v0.4.1

- Added deterministic zero-token pre-hydration (`run.hydrate_max_bytes`),
  compact `<= 1536B` `StageHandoff`, Token/USD usage ledger with resumable
  `--max-tokens` / `--max-cost-usd` stops, `auto|fast|dual` L1/L2 review lane
  routing, Angle B strict-maintainer audit, Round 2 coder escalation,
  `check --tier L1|L2`, line-anchored AI trailer patterns, `tests/` fixture
  classification, latest-comment GitHub issue intake, and worktree `--setup-cmd`.

## v0.4.0

- Added `no-slop-pr run` local Blueprint Bug-to-PR closed-loop pipeline
  (sanitized intake, triage, off-repo worktree, SHA-256 repro-first Red lock,
  bounded cross-model fix/review, verified `--resume`, Issue Endorsement Gate,
  and `run:` policy) and expanded the bundled Agent Skill to 6 files.

## v0.3.0

- Added `no-slop-pr triage` (pre-code 7-question kill-switch with
  `--mode contributor|maintainer`), the bundled Agent Skill
  (`skills/no-slop-pr/`), and `no-slop-pr init --skill` / `--agent`.
