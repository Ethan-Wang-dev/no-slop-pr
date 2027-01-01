
# Bug Discovery & Pre-Code Triage

Use this guide before opening a branch or editing code. It separates valuable, maintainer-wanted fixes from synthetic edge cases and defensive churn before any engineering or review effort is spent. For the reasoning behind these rules, read [maintainer-first-principles.md](maintainer-first-principles.md).

## 1. Calibrate on the Target Repository First

Before hunting for bugs or triaging an idea, learn the repository's actual norms:

- Read `CONTRIBUTING.md`, `AGENTS.md`, `.github/ISSUE_TEMPLATE/`, and `.github/pull_request_template.md` (if present).
- Read the target module's user-facing docs, inline contract comments, and closed historical issues before calling any public API behavior a bug.
- Scan the last 10–20 **merged** bug-fix PRs for expected diff size, test style, and commit conventions.
- Scan recent PRs **closed without merge** to see what maintainers reject.
- Identify the test runner and the owning test layout.

### Route by Change Kind (`triage --kind`)

Choose the kind by where the idea came from, not by which guard is easier to pass:

| `--kind` | Use when | Guards applied | Next step |
| --- | --- | --- | --- |
| `self_found` (default) | The bug came from code reading, an audit, or your own usage | Full 7-question kill-switch, plus `COLD_PATH_PRECONDITIONS` when more than 1 chained precondition has no `--issue-url` | Sections 3–6 below |
| `user_bug` | A real user reported the bug | Skips `COLD_PATH_PRECONDITIONS`; still blocks `UNREACHABLE_GO_CONTRADICTION` and `L3_REQUIRES_ISSUE_FIRST` | Caller-chain proof, then [external-issue-playbook.md](external-issue-playbook.md) |
| `feature` | The change adds a capability instead of repairing a promise | Always `ISSUE_FIRST`; a `GO` is blocked with `FEATURE_REQUIRES_ISSUE_FIRST` | [feature-issue-sop.md](feature-issue-sop.md) |

A user report proves demand, not reachability. Trace the caller chain for `user_bug` exactly as for a self-discovered bug.

## 2. Maintainer Self-Audit Playbook (`--mode maintainer`)

Maintainers can run the same discovery -> triage -> fix -> check -> review workflow on their own repository. Focus on four high-signal bug classes:

1. **Async & concurrency races**
   - Check-then-act gaps on files, locks, caches, or shared in-memory state.
   - Out-of-order completions overwriting newer state or resolving the wrong request.
   - Concurrent initialization, shutdown, cancellation, or double-close paths.
2. **Silent failures & swallowed errors**
   - Broad exception handlers returning empty results, `None`, or `False` while masking data loss or invalid input.
   - Ignored subprocess exit codes, partial file writes without atomic replacement, or silently dropped queue items.
   - Config or parser fallbacks that hide typos instead of failing loudly.
3. **State & resource leaks**
   - File descriptors, temp files, locks, child processes, sockets, or timers leaked when an exception or cancellation fires mid-operation.
   - Unbounded caches, event listeners, or retries that grow without cleanup.
   - Stale state left behind after partial failure, crash, or restart (`--resume`).
4. **Crash & boundary bugs**
   - Reachable `None`/empty/zero/negative inputs, non-UTF-8 bytes, paths with spaces or quotes, symlinks, timezone/DST transitions, or missing keys in real user configs.

Run `no-slop-pr triage --mode maintainer --idea "..."` on each candidate before editing code.

## 3. Five Evaluation Dimensions & Entrypoint-to-Sink Caller-Chain Proof

### Dimension 1 — Premise Reachability, Entrypoint-to-Sink Trace & Trust Boundary

Never propose a fix from reading an exported mid-layer helper in isolation and hand-injecting synthetic arguments.

1. **Start at an outermost real user entrypoint**: CLI subcommand or flag, HTTP/RPC/IPC handler, UI action, real hook or webhook, scheduled job, or public library API.
2. **Trace every hop down to the sink**: record exact `file:line` references through each validation, normalization, or stripping layer to the failing line.
3. **Drop immediately on broken chains**: if any upstream hop strips, normalizes, clamps, or rejects the assumed input, the inner bug is **unreachable**.
4. **Separate the trust boundaries**:
   - **Cross-trust-boundary inputs** (public GitHub issues/PRs, untrusted web payloads, remote packets) are judged by whether an external actor or broken caller can trigger them cheaply or automatically.
   - **Same-trust-boundary internals** (host-local configs, env-var overrides, local symlinks, internal state files requiring local privileges) are not attacker boundaries. **Never open "defensive hardening" PRs that tighten these paths and risk breaking working setups.**
5. **Be honest about gaps**: if callers or runtime wiring could not be inspected, mark `caller_reachability` as `unverified`.

### Dimension 2 — Detectability & Silent Failure

- A **loud fail-fast error** stops immediately and surfaces the problem.
- A **silent failure** (returning success while dropping data, corrupting persisted state, stalling a state machine, or swallowing errors) multiplies risk because monitoring stays green while damage spreads.

### Dimension 3 — Blast Radius & Reversibility

- Single isolated command vs. poisoning a shared queue, daemon, or repository-wide scheduled pipeline.
- Clean recovery by retry or restart vs. data loss, permanent corruption, credential leak, or an unintended side effect.

### Dimension 4 — Real-World Occurrence

- How often do normal users, automation, or standard concurrency timings hit the trigger within 1–2 ordinary workflow steps?
- Drop rare 3–4 step or offline chains (for example, stopped daemon + surviving orphan lock + manual garbage collection) *before* opening a branch.

### Dimension 5 — Fix Cost, Direction & Maintenance Tax (`Risk Reduced / Maintenance Burden`)

- **Two-Way Asymmetry Direction Check (mandatory on A-vs-B gaps)**: when path A blocks and path B allows, do not reflexively tighten B. Compare "tighten B to match A" with "relax A to match B" by product loss. If both directions are plausible and neither docs nor history settle it, return `ISSUE_FIRST`.
- **Pre-Coding Diff Budget Freeze**: default target **`<= 35` net production lines** and **`<= 80–90` net test lines**. A tight 5–25 line guard at the right boundary costs little; a 70+ line parser or state-machine rewrite is often rejected even for a real corner case.
- **Legitimate-Usage Breakage Check ("Who Does This Break?")**: when tightening validation or changing semantics, list **3 real legitimate existing usages** (cross-directory symlinks, env-var overrides, non-standard directories, documented contracts) and prove zero breakage. If working configs break without a real cross-trust-boundary threat, **DROP immediately**.
- **Split Distinct Problems Up Front**: one Issue or PR holds one cohesive defect within one risk tier, so a disputed contract change never drags down a clean fix.

## 4. The 5-Step Risk Decision Tree

Run this in order before writing line 1 of code, and again during independent review:

```text
Step 1 — Premise Reachability, Entrypoint Trace & Trust Boundary
  ├─ Outermost-to-sink caller chain broken, requires mid-layer hand-injected
  │  args, requires forged corruption, or tightens same-trust-boundary host
  │  settings/env vars -> DROP (synthetic or harmful hardening)
  └─ Proven hop-by-hop from real production entrypoint or untrusted external
     boundary -> Step 2

Step 2 — High-Severity / Silent / Shared-Blast Red Flags & Cold-Path Kill-Switch
  ├─ Requires >= 2 AND-chained non-default flags, remote/offline modes, or rare
  │  timing states WITHOUT a third-party user Issue -> DROP or ISSUE_FIRST
  │  (even if silent!)
  ├─ Real-world silent data/state corruption, irreversible loss, cross-boundary
  │  security break, deadlock/unbounded leak, or shared-service DoS on normal
  │  mainstream paths (<= 1 non-default precondition) -> Step 4
  └─ Loud fail-fast, reversible, isolated impact -> Step 3

Step 3 — Real-World Occurrence
  ├─ High or moderate frequency on normal user/agent main paths -> Step 4
  └─ Rare corner case (low probability + loud fail + reversible) -> DROP

Step 4 — Direction, Budget, Legitimate Usage & Risk-vs-Reward
  ├─ Breaks legitimate symlinks, env overrides, or documented public
  │  contracts -> DROP
  ├─ Fix direction is ambiguous (tighten B vs. relax A both plausible)
  │  -> ISSUE_FIRST
  ├─ B×R matrix below says DROP or ISSUE_FIRST -> follow the matrix
  ├─ Minimal, clear fix at the infection origin, within budget, zero
  │  legitimate breakage -> Step 5
  └─ Exceeds budget (scanner/state-machine rewrite, > 120 test lines)
     -> DROP, narrow scope, or ISSUE_FIRST

Step 5 — Repo Context, Scope Split & Duplicate Check
  └─ Clean duplicate search (open & closed Issues/PRs) + single cohesive risk
     tier + fits target repo's maintainer conventions -> GO
```

### Risk-vs-Reward Matrix (`B×R`)

A bug can be real, reproducible on default settings, and fixable in a few lines, and still be declined because the fix risks more than it returns (`playwright#45205`, `playwright#45206`). Score benefit and risk independently.

**User benefit**

| Level | Criteria |
| --- | --- |
| **B3 — High** | Primary outcome broken, silent corruption, irreversible loss, cross-trust-boundary security flaw, deadlock or leak, **or** a verified third-party user Issue on a mainstream workflow |
| **B2 — Medium** | Noticeable standalone failure on a default workflow, where no earlier root-cause error was shown, even without an external Issue |
| **B1 — Low** | Secondary symptom after a clear root-cause error, cosmetic noise, or a rare edge case with zero user complaints |

**Regression and complexity risk**

| Level | Criteria |
| --- | --- |
| **R1 — Low** | Tight origin guard on a narrow branch; no change to lifecycle, shared contracts, exception propagation, or cleanup order |
| **R2 — Medium** | Local state-machine or error-path change in a shared helper whose callers can all be enumerated |
| **R3 — High** | Broad catch or wrapper, changed teardown or hook-skipping semantics, global scheduler or runner change, public API change, or new class state |

**Decision**

| | **R1** | **R2** | **R3** |
| --- | --- | --- | --- |
| **B3** | `GO` | `GO` with an Invariant Ledger | `ISSUE_FIRST` or Draft PR, unless an L1/L2 origin fix is proven free of regressions |
| **B2** | `GO` | Tighten scope, else `ISSUE_FIRST` | `DROP`, unless backed by an external user Issue |
| **B1** | `DROP`; consider only on a welcoming repository at 1–3 lines | `DROP` | `DROP` immediately |

**3 hard red flags**

1. **Primary error already shown**: if users already see a clear, accurate root-cause error and nobody has reported the trailing symptom, benefit is **B1**.
2. **Blanket catch or skipped cleanup**: a fix that catches rejections around a generic timeout, step, or runner boundary, or silently skips `finally` or teardown hooks, is **R3**.
3. **Conservative maintainer signal**: where similar fixes have been closed as too risky, treat every **B1** cell and **B2 × R3** as `DROP` without exception.

## 5. Pre-Code 7-Question Kill-Switch (`no-slop-pr triage`)

1. **Real bug, real user pain?** Is this an observable defect, or theoretical symmetry, cosmetic trivia, or defensive speculation?
2. **Simple natural precondition?** List every non-default flag, config value, mode, platform, state, or step that must **all hold at the same time** in `niche_preconditions`:
   - Put each chained step in its own list item; never collapse several into one compound string.
   - Do not merge independent OR-branches into one list.
   - Do not count ordinary runtime events such as transient lock contention, network hiccups, or normal restarts.
   - Delta-minimize: strip any step whose removal still reproduces the bug.
3. **Verified caller reachability on live `main`?** Cite the `file:line` chain and confirm that any gating feature flag or UI/CLI entry is enabled on `main`. `unreachable` + `GO` is blocked by `UNREACHABLE_GO_CONTRADICTION`.
4. **Unmistakable user-visible impact?** Crash, wrong output, data loss, resource leak, security flaw, or broken workflow.
5. **Unambiguous direction, root cause, and tier?**
   - Direction settled, zero breakage of working setups, no downstream band-aid.
   - For core engine, state, concurrency, or protocol modules, verify the **Defect -> Infection -> Failure chain** and falsify at least **2 competing hypotheses** with code or experiment evidence.
6. **Worth the maintenance tax?** If a maintainer asks "Curious, how did you notice it?", is there a natural one-hop answer from mainstream use?
7. **Minimal fix and deterministic test plan?** Name the exact origin edit and a fail-to-pass test with zero `sleep` calls in the single owning test file.

If an audit evaluates five candidates and drops all five, the run **succeeded**. Never lower the bar to justify sunk research time.

## 6. Change Sizing: L1 / L2 / L3

| Tier | Scope | Policy & Required Rigor |
| --- | --- | --- |
| **L1** | `<= 35` net prod lines, localized origin fix, 0 invariant or public-contract changes | Direct `GO` if all 7 questions pass |
| **L2** | `36–70` net prod lines, focused cross-file state/error recovery, 0 public-contract changes | `GO` only with a 3–5 bullet Invariant Ledger, all 6 reverse edges verified, zero weakened tests, and dual-perspective review. Check first whether it splits into a small refactor plus a tiny behavioral fix |
| **L3** | `> 70` net prod lines, structural redesign, or public CLI/API/config/behavioral contract change | Always `ISSUE_FIRST` (enforced via `L3_REQUIRES_ISSUE_FIRST`) |

L1 and L2 map to `check --tier` values. L3 exists only at triage, and new capabilities use `--kind feature` instead.

## 7. Issue Endorsement Gate (`--issue-policy`)

Public GitHub issues can themselves be synthetic or AI-scanned cold paths. In `no-slop-pr run`, `--issue-policy` (or `run.issue_policy` in `.no-slop-pr.yml`) controls when a linked issue may lift the `COLD_PATH_PRECONDITIONS` cap:

| Policy | Default For | Behavior |
| --- | --- | --- |
| `require-endorsement` | `oss-pr` | Lifts the cap **only** when the issue author or a commenter has GitHub `author_association` in `OWNER`, `MEMBER`, or `COLLABORATOR`, or when the operator vouches with `--confirmed-issue` |
| `always-strict` | Opt-in high-rigor | Never lifts the cap from an issue URL alone; requires `<= 1` niche precondition unless `--confirmed-issue` is passed |
| `trust-issue` | `internal-dev` | Lifts the cap for any valid linked issue URL, which suits internal trackers where teammates already triaged the ticket |
