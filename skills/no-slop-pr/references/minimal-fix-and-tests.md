# Minimal Fix & Deterministic Tests

Use this guide after a candidate passes triage (`GO`). Read [author-antipatterns.md](author-antipatterns.md) alongside this file before editing code.

## 1. Fix at the Infection Origin

Trace backward along the **Defect -> Infection -> Failure** chain to the earliest line where state first diverges from intent, and fix it there.

- **No downstream band-aids**: do not parse, patch up, or re-normalize corrupted JSON/YAML/HTML/strings three functions downstream when fixing the producer takes 2 lines.
- **No speculative abstractions**: do not hoist local closure variables into new class fields, extract private helper methods, touch constructors, or add configuration knobs when a 1–2 line condition inside the existing listener or handler solves the bug cleanly.
- **Reuse sibling helpers**: before writing any serialization, path normalization, or parsing code, read sibling helpers in the same module so you match byte-preserving, newline-preserving, and error-handling conventions.
- **Zero unasked churn**: do not reformat untouched lines, rename unrelated symbols, refactor adjacent code, or edit unrelated/multi-locale documentation.

## 2. Pre-Coding Invariant Ledger (3–5 Bullets)

Before editing any core state machine, scheduler, concurrency, persistence, or protocol module (mandatory on `L2` fixes), write a short 3–5 bullet **Invariant Ledger** and carry it into review:

1. **State transition & input contract invariant**: what valid inputs and normal transitions continue to behave identically.
2. **Bug condition invariant**: what exact faulty input or transition now behaves correctly at the origin.
3. **Lock / cancel / error semantics invariant**: what ordering, error propagation, or exit codes hold when operations fail or abort mid-flight.
4. **Persisted-data & cleanup invariant**: what on-disk records, file handles, locks, timers, or child processes stay compatible and clean on every exit path.
5. **Downstream caller & existing-test invariant**: what callers, symlinks, env overrides, and existing test assertions remain unbroken.

If your planned change forces you to break one of these invariants or change a public contract, STOP and file an issue first (`ISSUE_FIRST`).

## 3. Six Core Reverse-Edge Checks

Over 90% of critical regressions in core modules live on reverse edges rather than the happy path. Walk your patch through all six before finalizing:

1. **Cancel / timeout mid-flight**: if `ctx.Done()`, `AbortSignal`, or a deadline fires halfway through, does the operation abort cleanly without hanging child processes or marking unfinished work done?
2. **Duplicate events & retry idempotency**: if a callback, webhook, tool result, or boundary event arrives twice (or the operation is retried with the same input), does it converge cleanly instead of duplicating records or corrupting state?
3. **Out-of-order concurrency & shared-state races**: if an older turn/request finishes after a newer one starts, or two workers overlap, is stale completion gated by the owning ID so it cannot overwrite active state or breach shared budgets?
4. **Non-fatal error & partial-failure rollback**: if step 2 of 3 raises an error, are earlier mutations rolled back or kept atomic rather than leaving half-written memory, files, or checkpoints?
5. **Resource & lifecycle leaks**: are open files, temp files, locks, child process trees, goroutines/tasks, sockets, timers, and listeners cleaned up in `finally` / `with` / `defer` blocks on every early-return and error path?
6. **Crash / restart / `--resume` compatibility**: does the fix handle existing, older, or truncated persisted state cleanly after a crash or fresh process restart without skipping unfinished work or deadlocking?

Only add guards for edges actually reachable on your fix path — never invent unreachable defensive branches.

## 4. Stage 3 Diff-Bloat Circuit Breaker

Freeze your diff budget before editing (default `L1`: `<= 35` net prod lines, `<= 80–90` net test lines; `L2` core cap: `36–70` net prod lines).

- **Stop-and-trim trigger**: if your implementation balloons past **2x the planned production line estimate** (or `> 50` net prod lines on an `L1` fix, or `> 120` net test lines), **STOP before review**.
- Re-ask whether a single truth-state check or narrower scope fixes the core defect cleanly.
- Strip redundant fixture boilerplate, duplicate provider loops, and unrelated helper extractions before running `check` or `review`.

## 5. Legitimate-Usage Breakage Red-Team Check ("Who Does This Break?")

Whenever a patch tightens input validation, alters path/symlink handling, or changes existing semantics:

1. Explicitly list **3 real legitimate existing configurations** — especially cross-directory symlinks, custom environment-variable overrides, non-standard working folders, and documented `docs/` contracts.
2. Verify that every one of those 3 workflows continues to work unchanged.
3. Prove the fix end-to-end with zero mocks against real production entry points (never rely solely on feeding synthetic arguments directly to a mid-layer helper without verifying real outermost callers pass that input).

## 6. Repro-First Fail-to-Pass, Immutable Tests & Zero-`sleep` Concurrency

Write focused tests in the **single owning test file** for the module you changed (never spawn a new test file per small fix unless the codebase convention requires it):

- **Repro-first Fail-to-Pass discipline**:
  - Write or isolate the minimal failing reproduction **before** implementing the fix.
  - A regression test should fail on the old code for the reported reason. Run it without the fix to check.
  - Assert the behavior a user would notice, not that a new branch or option was executed.
  - If a test is impractical, explain why and describe the manual check. Do not add a test that cannot fail.
  - Prove **Red** (non-zero exit / exact bug failure) on the unmodified base commit, then **Green** (exit `0`) after your minimal fix.
  - Verify mutation soundness: reverting any newly added production branch or guard must break at least one test assertion.
  - Under `no-slop-pr run`, the harness automates this phase by proving Red first and SHA-256 locking the reproduction file(s) (`--repro-cmd` / `--repro-file`) so Fix rounds cannot weaken the repro test unless `--allow-repro-edit` is explicitly passed.
- **Immutable existing tests (hard rule)**:
  - **NEVER** delete, comment out, relax, or weaken an existing test assertion to make a patch pass (unless official docs or upstream commits prove the existing test itself was wrong, and disclose that explicitly in the PR body).
  - Never downgrade strict checks (`==`, `toBe`, `assertEqual`) to weak checks (`is not None`, `toBeDefined`, `assertTrue(x)`).
  - Never hide existing assertions under newly added `if` branches or mark tests `.skip` / `.only` / `#[ignore]`.
  - Never rename test files or functions out of test discovery.
- **Zero-`sleep` deterministic concurrency/async tests**:
  - Never use `time.sleep`, `time.Sleep`, non-zero `asyncio.sleep`, `setTimeout` polling, `page.waitForTimeout`, or `Thread.sleep` to race timing windows.
  - Synchronize deterministically using channels, `sync.WaitGroup`, barriers, `threading.Event`, `asyncio.Event`, deferred promises, or fake clocks/timers, and always release deferred test gates in `finally` before teardown/dispose.
  - Stress-verify concurrency fixes with race detectors or repeated runs (e.g., `-race -count=5` or looped invocations).
- **Test restraint**:
  - Add a test only when it guards a costly regression (data loss, security, race, wire/parser break, cross-platform path bug).
  - Hardcode literal expectations, test each behavioral invariant once on a realistic case, and avoid per-provider copy-paste loops that bloat CI runtime.

## 7. Pre-Push Gate Sequence

Run verification in strict order before pushing (or let `no-slop-pr run` orchestrate it):

1. **Local test & changed-file gate**: run the owning test file plus the repo's lint, format, and typecheck commands with bounded concurrency. Never pass `--no-verify`.
2. **Zero-token deterministic floor**:
   ```sh
   no-slop-pr check --base origin/main
   # Add --draft pr-body.md if you prepared a PR description
   ```
   Fix every reported error in code, tests, commits, or drafts. Never edit `.no-slop-pr.yml`, pass `--no-config`, or set `NO_SLOP_PR_SKIP=1` to bypass failures.
3. **Cross-model review**:
   ```sh
   no-slop-pr review --skip-check --base origin/main --author-model <your-model-id>
   ```
   Pass `--pr-body <file>` when you have a draft description, and `--issue-url` / `--issue-author` when fixing a linked GitHub issue.
4. **Act on verdict**:
   - `SHIP` (exit `0`): clean PR ready for human sign-off and push.
   - `FIX_FIRST` (exit `1`): fix all findings, commit, and re-run both `check` and `review` on the new `HEAD` SHA.
   - `DROP` (exit `1`): stop and do not push.
