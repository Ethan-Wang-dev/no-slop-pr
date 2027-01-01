# Changelog

Notable changes to `no-slop-pr`.

## v0.6.0

Adds candidate kinds to `triage`, a `feature` budget tier to `check`, optional
receipt fields and unchecked-check warnings to `verify`, a five-dimension Angle
B rubric with non-blocking nits, and a zero-LLM diagnostic for stuck `run`s.

### Upgrade notes

- **Upgrade without config changes**: the new `verify` keys have
  backward-compatible defaults, and the new receipt fields are skipped when
  absent. `check` now warns with `ON_DEFAULT_BRANCH` on `main`/`master` (and `verify` runs `check` unless `--skip-check`).
- **Before committing the new `verify` keys**: upgrade local hooks and CI
  runners first. Earlier versions exit `2` on unknown keys.
- **Review outcomes can change**: `nit` findings, Angle B `nits`, and
  `subtraction_suggestions` no longer block. Any `score_total` supplied by the
  model is ignored.
- **Run state is unchanged**: `RunState.schema_version` stays `1` and
  `RunPolicy` stays at `9` keys.

### Added

- **`triage --kind self_found|user_bug|feature`** (default `self_found`):
  - `self_found` keeps the strict 7-question kill-switch, including
    `COLD_PATH_PRECONDITIONS`.
  - `user_bug` skips `COLD_PATH_PRECONDITIONS` for user-reported bugs. It still
    enforces `UNREACHABLE_GO_CONTRADICTION` and `L3_REQUIRES_ISSUE_FIRST`.
  - `feature` always requires `ISSUE_FIRST` and blocks `GO` with
    `FEATURE_REQUIRES_ISSUE_FIRST`.
- **`check --tier feature`**: defaults to `400` net / `600` added lines for prod
  and the same for tests, with `allow_doc_changes=true`,
  `require_prod_files=true`, and `warn_prod_net_lines=400`. Stricter explicit
  repo caps still apply, and `budget.enforce` still defaults to `warn`. `L1` and
  `L2` are unchanged, and `L3` is still rejected with `ConfigError`.
- **`verify` config keys**:
  - `verify.max_dup_check_age_minutes` (default `15.0`)
  - `verify.require_feature_branch` (default `false`: `ON_DEFAULT_BRANCH` is a
    warning; `true`: an error)
  - `verify.require_distinct_session_ids` (default `false`): validates
    external orchestrator-supplied multi-role `session_ids` (`>= 2` distinct
    roles, pairwise distinct IDs; single-role fails with
    `INSUFFICIENT_SESSION_IDS`). `build_receipt` never fabricates session IDs.
- **8 optional receipt fields**, validated only when present: `session_ids`,
  `stage_timestamps` (`stage15_completed_at`, `stage4_completed_at`,
  `live_dup_checked_at`), `live_dup_conflicts`, `effective_max` (`100|90`),
  `calibrated_reason` (at least 15 characters, required for `90`),
  `audit_flags`, `invariant_ledger`, and `reverse_edges_checked`. New error
  codes include `NON_INDEPENDENT_SESSIONS`, `INVALID_SESSION_IDS`,
  `STALE_DUP_CHECK`, `ORDER_VIOLATION`, `LIVE_DUP_CONFLICT`,
  `MISSING_CALIBRATED_REASON`, and `INVALID_EFFECTIVE_MAX`.
- **Finding severity**: Angle A `findings[]` accept an optional
  `severity: "blocker" | "nit"` (default `"blocker"`). Nits display with `[nit]`
  and never block `SHIP` or trigger `FIX_FIRST`.
- **Controversy Transparency Banner**: appears at the top of `pr-draft.md` and
  the human-readable review output when any round surfaced unverified or
  unreachable callers, `DROP`/`FIX_FIRST`, vetoes, blocking issues, dissent, or
  a low score.
- **Stuck diagnostic**: when `run` escalates at `max_rounds`, it writes
  `stuck-diagnostic.json` and `stuck-diagnostic.md` next to
  `escalation-summary.md` without calling a model. Routes are
  `direction_divergence`, `complexity_stuck`, and `rule_false_positive`. The
  JSON keys are `schema_version`, `run_id`, `route`, `route_reason`,
  `repro_locked`, `attempts`, `suspect_locations`, `next_action_options`, and
  `slice_context` (reserved, currently `null`).
- **3 Agent Skill references**: `maintainer-first-principles.md`,
  `feature-issue-sop.md`, and `feature-implementation-playbook.md`. The bundled
  skill now has 9 files: `SKILL.md` plus 8 references.
- **5 eval contract cases** (`V06-001`..`V06-005`) for `v0.6`: `.changeset`
  `meta` vs `README.md` `doc`, `--tier feature` budget, and `ON_DEFAULT_BRANCH`
  warn/block. The suite is now `53/53` exact matches, up from `48/48`.
- **`verify` flags**: `--ai-used {yes,no}`, `--pr-body-file PATH`, and the
  `--verify-repro` flags from `check`.

### Changed

- **`verify` unchecked-check warnings**: `verify` now warns with
  `AI_POLICY_NOT_CHECKED` when AI use is neither declared nor inferred from a
  commit trailer, and with `REPRO_VERIFY_NOT_RUN` when `--verify-repro` is
  omitted. Exit codes are unchanged, but `warning_count` may now be non-zero.
  Receipt verification reports `disclosure_status: "not_checked"` instead of
  `"not_required"` when AI use is unknown.

- **Angle B rubric**: reviewers return a `scores` object and Python computes
  `score_total`. Dimensions are `signal` (20), `scope_correctness` (20),
  `verification` (25), `risk_honesty` (15), and `readability` (20). A null
  `readability` lowers the base maximum to 80.
- **Angle B calibration**: `effective_max` can be `100`, `90`, `80`, or `70`.
  `90` and `70` require a `calibrated_reason` of at least 15 characters. Pass
  bars:

  | Tier | `100` | `90` | `80` | `70` |
  | --- | --- | --- | --- | --- |
  | `L1` | `85` | `82` | `68` | `64` |
  | `L2` and other non-`L1` | `90` | `86` | `72` | `67` |

- **Changeset files**: `.changeset/*.md`, except `README.md`
  (case-insensitive), now classify as `meta`. They are excluded from budgets and
  `UNALLOWED_DOC_CHANGES`.

### Fixed

- **Receipt verdict alias**: `verify` now accepts `FIX_FIRST` alongside `FIX`;
  both block with `VERDICT_FIX`. Unknown verdicts still fail with
  `INVALID_VERDICT`.
- **Receipt template parity**: `verify --template` now includes all 8 optional
  `v0.6` receipt fields with valid default types and deliberately stale
  placeholder timestamps (`2026-01-01T00:00:00Z`).

## v0.5.1

This release adds optional delta-only import boundary enforcement
(`boundaries:` / `CHK-IMPORT-BOUNDARY`) in `check` and three strictly
advisory semantic review dimensions (`REV-MECHANISM`, `REV-LAYER`,
`REV-ROOT-CAUSE`) with deterministic citation grounding in `review`.

### Upgrade notes

- **Upgrade without config changes**: `check` is completely unchanged when
  `boundaries:` is absent or empty (no `boundaries` JSON key and zero
  `CHK-IMPORT-BOUNDARY*` findings). `review` adds the advisory
  `semantic_review` top-level JSON key without ever changing `verdict`,
  `passed`, or exit codes.
- **Before committing `boundaries:`**: upgrade local hooks and CI runners to
  `v0.5.1` first; `v0.5.0` exits `2` on the unknown `boundaries:` section.
- **Strict JSON consumers**: allow the optional `boundaries` key in `check`
  output (omitted when no boundary rules are configured) and the additive
  `semantic_review` top-level key in `review` output.

### Added

- **3-level YAML `boundaries.<rule-id>` section (`config.py`)**:
  - Narrowly enables 3-level parsing for `_RULE_MAP_SECTIONS = {"boundaries"}`
    only; 3-level nesting under any other section (e.g. `budget.nested.deep`)
    and 4-level nesting under `boundaries` remain rejected with exit `2`.
  - Rule fields: `from` (required non-empty glob list), `exclude` (optional
    glob list), `deny` (required non-empty segment-prefix list, `*` rejected),
    `reason` (required non-blank single-line string), and `level` (optional
    `block | warn`).
  - `render_config_yaml` accepts either a profile name or a `Config` instance
    and round-trips `boundaries:` cleanly.
- **Delta-only import boundary check (`CHK-IMPORT-BOUNDARY`)**:
  - Checks only newly added imports (`HEAD - base`) across Python (`ast` with
    relative import resolution and syntax-error text fallback on both sides),
    Go, JS/TS, and Rust with whole-segment prefix matching (`.`, `/`, `::`).
  - Finding codes: `CHK-IMPORT-BOUNDARY` (`error` for `block` or unset Python
    AST; `warning` for `warn` or unset non-Python/fallback),
    `CHK-IMPORT-BOUNDARY-RELAXED` (`warning` when base rules are weakened or
    HEAD config becomes unparsable; tightening never triggers),
    `CHK-IMPORT-BOUNDARY-DEGRADED` (`warning` on Python AST fallback), and
    `CHK-IMPORT-BOUNDARY-NATIVE` (`notice` when native gate configs such as
    `.golangci.yml` with `depguard`, ESLint with `no-restricted-imports` /
    `no-restricted-paths`, `DEPS.list`, `import-restrictions.yaml`,
    `layersChecker.ts`, or `deps_test.go` change while `boundaries:` is active).
  - Documented blind spots: no auto-inferred layers, dynamic `import()`, path
    aliases, or transitive dependency graphs.
- **Advisory semantic review dimensions (`REV-MECHANISM`, `REV-LAYER`,
  `REV-ROOT-CAUSE`) in `review`**:
  - Cache-stable `SEMANTIC_REVIEW_BLOCK` appended to the static prompt prefix
    in `review` (while `build_prompt` with default arguments stays
    byte-identical to `v0.5.0`).
  - Bounded, redacted, JSON-per-line `BASE CONTEXT` pre-processing via
    `git grep -n -I -w -F -e` (40 identifiers, 5 hits/identifier, 200 chars/hit,
    12,000 total chars; skips binaries, lockfiles, and secret files).
  - Deterministic post-processing citation grounding via `git show <sha>:<path>`
    (±3 line tolerance, minimum 6 non-space chars, path traversal and secret-file
    rejection), claim-class & required-evidence bucketing (`verified`,
    `unverified`, `clear`, `insufficient_context`), structured `parse_errors`,
    stable `fingerprint`, `citation_grounding_rate`, and `advisory_warnings`.
  - **Strictly advisory-only**: `verdict`, `passed`, and exit codes are computed
    before `semantic_review` runs and are never altered by semantic output;
    unverified item claims are omitted from human output.
- **Skill sync (`skills/no-slop-pr/`)**: added pre-coding guidance to check for
  existing mechanisms, justify the abstraction layer, and state reproduced
  behavior and user-visible assertions across `SKILL.md`,
  `author-antipatterns.md`, `minimal-fix-and-tests.md`, and
  `review-and-pr-rubric.md`.
- **Eval & integration tests**: expanded `eval/` with `CHK-IMPORT-BOUNDARY`
  regression cases and added end-to-end tests covering `VAL-101`..`VAL-130`.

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
- `check --pr-body-file` and `--draft` scan supplied files for secrets, local
  home paths, `extra_blocked_patterns`, and (under `ai_policy.trailer: deny`
  or legacy `checks.block_ai_trailers: true`) AI footers
  (`FORBIDDEN_AI_TRAILER`). `review --pr-body` parses the PR body for
  disclosure verification and does not run `FORBIDDEN_AI_TRAILER` footer
  scanning on the PR body (only `check --pr-body-file` and `--draft` scan
  PR-body/draft footers).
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
