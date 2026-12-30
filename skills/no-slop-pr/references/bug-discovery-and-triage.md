# Bug Discovery & Pre-Code Triage

Use this guide before opening a branch or editing code. Its goal is to find genuinely valuable bugs and kill synthetic, unreachable, or low-value ideas before spending engineering or review time.

## 1. Calibrate on the Target Repository First

Before hunting for bugs, spend 2 minutes reading the repository's actual norms:

- Read `CONTRIBUTING.md`, `AGENTS.md`, and `.github/pull_request_template.md` (if present).
- Scan the last 10-20 **merged** bug-fix PRs to learn expected diff size, test style, and commit conventions.
- Scan recent **closed without merge** PRs to see what maintainers reject (speculative hardening, broad refactors, breaking backward compatibility, unrequested style churn).
- Identify the repository's test runner and owning test layout so you know how fixes are verified locally.

## 2. Maintainer Self-Audit Playbook

Maintainers can run the exact same discovery -> triage -> fix -> check -> review workflow on their own repository (`--mode maintainer`) to surface real bugs hiding in production paths.

Focus audits on four high-signal bug classes:

1. **Async & concurrency races**
   - Check-then-act gaps on files, locks, caches, or shared in-memory state.
   - Out-of-order async completions overwriting newer state or resolving the wrong request.
   - Concurrent initialization, shutdown, or double-close paths.
2. **Silent failures & swallowed errors**
   - Broad exception handlers returning empty results, `None`, or `False` while masking data loss or invalid input.
   - Ignored subprocess exit codes, partial file writes without atomic replacement, or silently dropped queue items.
   - Config or parser fallbacks that hide typos instead of failing loudly.
3. **State & resource leaks**
   - File descriptors, temp files, locks, sockets, subprocesses, or timers leaked when an exception or cancellation fires mid-operation.
   - Unbounded caches, event listeners, or retries that grow without cleanup.
   - Stale state left behind after partial failure, crash, or restart.
4. **Crash & boundary bugs**
   - Reachable `None`/empty/zero/negative inputs, non-UTF-8 bytes, paths with spaces or quotes, symlinks, timezone/DST transitions, or missing keys on real user configs.

For each candidate you find, run `no-slop-pr triage --mode maintainer --idea "..."` before editing code.

## 3. Entrypoint-to-Sink Caller-Chain Proof

Never propose a fix solely from reading a mid-layer helper in isolation. Prove reachability on live `main`:

1. **Start at an outermost entrypoint**: CLI subcommand/flag, HTTP/RPC handler, UI action, webhook/event listener, scheduled job, or public library API.
2. **Trace every hop down to the sink**: record exact `file:line` references from input ingestion to the failing statement.
3. **Check every upstream guard**: if an outer layer already validates, normalizes, clamps, or rejects the triggering input, the inner bug is **unreachable** — stop and drop it.
4. **Be honest about gaps**: if you could not inspect callers or runtime wiring, mark reachability as `unverified` rather than assuming it is reachable.

### Same-Trust-Boundary Warning

Do not add "defensive hardening" checks that break existing working user setups within the same trust boundary:

- Local symlinks, custom config/data directories, environment variable overrides, and user-managed plugins are normal user configurations, not attacker boundaries.
- Before rejecting a path, symlink, flag, or config value, confirm an actual trust boundary is crossed and that existing documented setups keep working.

## 4. Pre-Code 7-Question Kill-Switch

Every candidate idea must pass all seven questions before you write line 1 of code (automated by `no-slop-pr triage`):

1. **Real bug / real user pain?** Is this an observable defect hitting real users, or merely theoretical code symmetry / defensive speculation?
2. **Simple natural precondition?** List every non-default flag, config value, platform, state, or multi-step sequence that must **all hold at the same time** (AND-chained) to trigger the bug in `niche_preconditions`.
   - Put **each chained step in its own separate list item** — never collapse 3-4 chained steps into a single compound sentence.
   - Do **not** concatenate independent OR-branches into one list.
   - Do **not** count ordinary runtime events (transient lock contention, network hiccups, normal restarts) as niche preconditions.
   - If more than 1 niche precondition is required without a real linked user issue, default to `DROP` or `ISSUE_FIRST`.
3. **Verified caller reachability on live `main`?** Can you cite an actual entrypoint-to-sink path (`verified`), or is it `unreachable` / `unverified`?
4. **Unmistakable user-visible impact?** Does the bug cause a crash, wrong output, data loss/corruption, leak, security flaw, or broken workflow?
5. **Unambiguous fix direction at the infection origin?** Does the fix resolve the root cause cleanly without breaking existing setups or adding downstream rewrite bloat?
6. **Worth the maintenance tax?** Answer skeptically: *"How would a real user hit this, and is it worth the ongoing code and test complexity?"*
7. **Minimal fix & deterministic test plan?** Can you name the exact minimal origin edit and a deterministic test (zero `sleep` calls, single owning test file) that fails before the fix and passes after?

### `ZERO_SHIP_SUCCESS` Mindset

If a bug hunt or self-audit examines 5 candidates and drops all 5, that run **succeeded**. Shipping zero noisy PRs preserves maintainer trust and codebase simplicity.

## 5. Change Sizing: L1 / L2 / L3

Classify scope before writing code:

| Tier | Scope | Policy |
| --- | --- | --- |
| **L1** | `<= 35` net prod lines, localized origin fix, no public contract change | Direct `GO` if all 7 questions pass |
| **L2** | `36-70` net prod lines, focused multi-site fix, no public contract change | `GO` only with clear root-cause justification and tight diff discipline |
| **L3** | `> 70` net prod lines OR changes public CLI/API/config/behavioral contract | Always `ISSUE_FIRST` before coding (enforced by `no-slop-pr triage` via `L3_REQUIRES_ISSUE_FIRST`) |
