# Minimal Fix & Deterministic Tests

Use this guide only after a candidate passes `no-slop-pr triage` with `GO`.

## 1. Fix at the Infection Origin

Trace backward from the symptom to the earliest line where bad state is created, dropped, or misparsed, and fix it there.

- **No downstream band-aids**: do not parse, patch up, or re-normalize corrupted output three functions downstream when fixing the producer takes 2 lines.
- **No speculative abstractions**: do not add new classes, helper modules, configuration knobs, constructor parameters, or fields when a focused edit in existing code solves the problem.
- **Zero unasked churn**: do not reformat untouched lines, rename unrelated symbols, refactor adjacent code, or edit documentation unless the repository explicitly requires it.
- **Preserve working setups**: keep existing symlinks, custom paths, env overrides, and documented defaults intact.

## 2. Pre-Coding Invariant Ledger (3-5 Bullets)

Before editing any file, write a short 3-5 bullet ledger of invariants your fix must uphold:

1. **Input / contract invariant**: what valid inputs continue to behave identically.
2. **Bug condition invariant**: what exact faulty input or state now behaves correctly.
3. **Failure behavior invariant**: what error or fallback happens when invalid input or I/O failure occurs.
4. **State / cleanup invariant**: what resources or state stay clean on both success and failure paths.
5. **Compatibility invariant** (when relevant): what platform, config, or symlink setups remain unaffected.

If your planned change requires breaking one of your own invariants or introducing new public behavior, stop and reconsider `ISSUE_FIRST`.

## 3. Six Reverse-Edge Checks

Before finalizing your edit, mentally walk your patch through all six failure edges:

1. **Cancel / timeout**: If the call is cancelled or times out halfway through, does it abort cleanly without hanging child processes or leaving corrupt state?
2. **Retry / idempotency**: If the operation is retried with the same input, does it converge cleanly instead of duplicating records or failing differently?
3. **Race / out-of-order**: If two invocations overlap or async callbacks finish out of order, can older work clobber newer state?
4. **Partial-failure rollback**: If step 2 of 3 raises an error, are earlier side effects rolled back or kept atomic?
5. **Resource leak**: Are open files, temp files, locks, sockets, timers, and listeners closed in `finally` / `with` / `defer` blocks on every exit path?
6. **Restart / resume**: Does the fix work cleanly with existing on-disk state and after a fresh process restart?

Only add handling for edges that are actually reachable on your fix path — do not invent unreachable guards.

## 4. Honest Deterministic Tests

Write focused tests in the **single owning test file** for the module you changed:

- **Prove red-before-fix, green-after-fix**: run the new test against the base code (or with your production edit temporarily stashed/reverted) to verify it fails for the exact bug you are fixing, then passes with the fix applied.
- **Zero `sleep` tests**: never use `time.sleep`, `asyncio.sleep(>0)`, `setTimeout` polling, `page.waitForTimeout`, or `Thread.sleep`. Synchronize deterministically using events, barriers, queues, callbacks, or fake clocks/timers.
- **Never weaken existing tests**:
  - Never delete or comment out existing assertions.
  - Never downgrade strict checks (`==`, `toBe`, `assertEqual`) to weak checks (`is not None`, `toBeDefined`, `assertTrue(x)`).
  - Never hide existing assertions under newly added `if` branches or mark tests `.skip` / `.only` / `#[ignore]`.
  - Never rename test files or functions out of test discovery.
- **Test the real code path**: avoid mocks that stub out the very function or condition you fixed.
- **Keep tests lean**: cover the regression and directly adjacent boundary cases without adding redundant parametrized matrices that bloat CI time.

## 5. Pre-Push Gate Sequence

Run the verification steps in order before pushing:

1. **Local test suite**: run the owning test file and any fast project lint/type checks.
2. **Zero-token floor**:
   ```sh
   no-slop-pr check --base origin/main
   # Add --draft pr-body.md if you prepared a PR description
   ```
   Fix every reported error in code, tests, commit messages, or drafts. Never edit `.no-slop-pr.yml`, pass `--no-config`, or set `NO_SLOP_PR_SKIP=1`.
3. **Cross-model review**:
   ```sh
   no-slop-pr review --skip-check --base origin/main --author-model <your-model-id>
   ```
   Pass `--pr-body <file>` when you have a draft description, and `--issue-url` / `--issue-author` when fixing a linked GitHub issue.
4. **Act on verdict**:
   - `SHIP` (exit `0`): clean PR ready to push.
   - `FIX_FIRST` (exit `1`): fix all findings, commit, and re-run `check` and `review`.
   - `DROP` (exit `1`): stop and do not push.
