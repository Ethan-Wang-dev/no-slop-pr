# Bug Discovery & Pre-Code Triage

Use this guide before opening a branch or editing code. Its goal is to separate genuinely valuable, maintainer-wanted fixes from synthetic edge cases and over-engineered defensive churn before spending engineering or review effort.

## 1. Calibrate on the Target Repository First

Before hunting for bugs or triaging an idea, spend 2 minutes reading the repository's actual norms:

- Read `CONTRIBUTING.md`, `AGENTS.md`, `.github/ISSUE_TEMPLATE/`, and `.github/pull_request_template.md` (if present).
- Read the target module's own user-facing docs/specs (`docs/`), inline contract comments, and closed historical issues before treating any public API behavior as a bug. Never judge "expected behavior" from code symmetry alone.
- Scan the last 10–20 **merged** bug-fix PRs to learn expected diff size, test style, and commit conventions.
- Scan recent **closed without merge** PRs to see what maintainers reject (speculative hardening, broad refactors, breaking backward compatibility, unrequested style churn).
- Identify the repository's test runner and owning test layout so you know how fixes are verified locally.

## 2. Maintainer Self-Audit Playbook (`--mode maintainer`)

Maintainers can run the exact same discovery -> triage -> fix -> check -> review workflow on their own repository (`--mode maintainer`) to surface real bugs hiding in production paths.

Focus audits on four high-signal bug classes:

1. **Async & concurrency races**
   - Check-then-act gaps on files, locks, caches, or shared in-memory state.
   - Out-of-order async completions overwriting newer state or resolving the wrong request.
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
   - Reachable `None`/empty/zero/negative inputs, non-UTF-8 bytes, paths with spaces or quotes, symlinks, timezone/DST transitions, or missing keys on real user configs.

For each candidate you find, run `no-slop-pr triage --mode maintainer --idea "..."` before editing code.

## 3. Five Evaluation Dimensions & Entrypoint-to-Sink Caller-Chain Proof

Evaluate every candidate across five concrete dimensions (inspired by actionable risk decision trees, FMEA severity/occurrence/detectability, trust-boundary security triage, and OSS maintenance-tax discipline):

### Dimension 1 — Premise Reachability, Entrypoint-to-Sink Trace & Trust Boundary

Never propose a fix from reading an exported mid-layer helper in isolation and hand-injecting synthetic arguments.

1. **Start at an outermost real user entrypoint**: CLI subcommand/flag, HTTP/RPC/IPC handler, UI action, real Hook/webhook, scheduled job, or public library API.
2. **Trace every hop down to the sink**: record exact `file:line` references through every intermediate validation, normalization, or stripping layer down to the failing line.
3. **Drop immediately on broken chains**: if any upstream hop already strips, normalizes, clamps, or rejects the assumed input, the inner bug is **unreachable** — stop and `DROP`.
4. **Cross-trust-boundary vs. same-trust-boundary**:
   - **Cross-trust-boundary inputs** (public GitHub issues/PRs, untrusted web payloads, remote network packets) are judged by whether an external actor or broken caller can trigger them cheaply/automatically.
   - **Same-trust-boundary internals** (host-local user configs, env-var overrides, local symlinks, internal state files requiring local privileges) are NOT attacker boundaries. **Never open "defensive hardening" PRs that tighten same-trust-boundary host configuration paths and risk breaking working user setups.**
5. **Be honest about gaps**: if you could not inspect callers or runtime wiring, mark `caller_reachability` as `unverified` rather than assuming it is reachable.

### Dimension 2 — Detectability & Silent Failure

- A **loud fail-fast error** stops immediately and surfaces the problem.
- A **silent failure** (returning success while dropping data, corrupting persisted state, stalling a state machine, or swallowing errors) multiplies risk because monitoring stays green while damage spreads.

### Dimension 3 — Blast Radius & Reversibility

- Single isolated command vs. poisoning a shared queue, daemon, or repository-wide scheduled pipeline.
- Easily reversible (retry/restart recovers cleanly) vs. irreversible (data loss, permanent disk corruption, credential leak, unintended side effect).

### Dimension 4 — Real-World Occurrence

- How often normal users, automation, or standard concurrency/async timings encounter the trigger in 1–2 ordinary workflow steps.
- Drop rare 3–4 step or offline precondition chains (e.g., stopped daemon + surviving orphan lock + manual garbage collection) *before* opening a branch.

### Dimension 5 — Fix Cost, Two-Way Asymmetry Direction & Maintenance Tax (`Risk Reduced / Maintenance Burden`)

- **Two-Way Asymmetry Direction Check (Mandatory on A-vs-B Gaps)**: Whenever code path A blocks and code path B allows (or vice versa), do NOT reflexively "fix" by tightening B. Explicitly compare BOTH directions ("tighten B to match A" vs. "relax A to match B") by **product loss asymmetry** (for example, skipping a recurring timer ticks again later, whereas dropping a one-shot event loses it permanently). If both directions have plausible product trade-offs not settled in docs or git history, **file an Issue first (`ISSUE_FIRST`)** to align direction instead of guessing in a PR.
- **Pre-Coding Diff Budget Freeze**: Freeze your diff budget BEFORE opening a worktree — default target **`<= 35` net production lines** and **`<= 80–90` net test lines**. A tight 5–25 line guard at the right boundary carries near-zero long-term tax; a sprawling 70+ line parser/state-machine rewrite or 200-line test suite imposes permanent maintenance burden even for real corner cases.
- **Legitimate-Usage Breakage Check ("Who Does This Break?")**: Whenever tightening validation or changing existing semantics, list **3 real legitimate existing usages** (cross-directory symlinks, custom env-var overrides, non-standard directories, documented `docs/` contracts) and prove zero breakage. If tightening breaks working configs without a real cross-trust-boundary threat, **DROP immediately**.
- **Split Distinct Problems / Risk Tiers Up Front**: One Issue / PR = one cohesive defect within one risk tier. If one discovery touches two separate subsystems or mixes a clean bug fix with a disputed public-contract change, split them before coding so a disputed contract never drags down a clean fix.

## 4. The 5-Step Risk Decision Tree

Run this tree in order before writing line 1 of code (and again during independent review):

```text
Step 1 — Premise Reachability, Entrypoint Trace & Trust Boundary
  ├─ Outermost-to-sink caller chain broken, requires mid-layer hand-injected
  │  args, requires forged corruption, or tightens same-trust-boundary host
  │  settings/env vars -> DROP (synthetic or harmful hardening)
  └─ Proven hop-by-hop from real production entrypoint or untrusted external
     boundary -> Step 2

Step 2 — High-Severity / Silent / Shared-Blast Red Flags & Cold-Path Kill-Switch
  ├─ Requires >= 2 AND-chained non-default flags, remote/offline modes, or rare
  │  timing states WITHOUT an endorsed third-party user Issue (fails "Curious,
  │  how did you notice it?" litmus) -> DROP or ISSUE_FIRST (even if silent!)
  ├─ Real-world silent data/state corruption, irreversible loss, cross-boundary
  │  security break, deadlock/unbounded leak, or shared-service DoS on normal
  │  mainstream paths (<= 1 non-default precondition) -> Step 4
  └─ Loud fail-fast, reversible, isolated impact -> Step 3

Step 3 — Real-World Occurrence
  ├─ High or moderate frequency on normal user/agent main paths -> Step 4
  └─ Rare corner case (low probability + loud fail + reversible) -> DROP

Step 4 — Direction Proof, Diff Budget, Legitimate-Usage & Maintenance Tax Check
  ├─ Tightening/semantic change breaks legitimate symlinks, env overrides, or
  │  documented public contracts -> DROP
  ├─ Code-asymmetry fix direction is ambiguous (tighten B vs. relax A both
  │  plausible by product loss) -> ISSUE_FIRST to align with maintainer
  ├─ Minimal, clear fix at the infection origin (default budget: <= 35 net prod
  │  lines, <= 80-90 net test lines; zero legitimate breakage) -> Step 5
  └─ Exceeds budget (scanner/state-machine rewrite, > 120 test lines, or rare
     multi-step offline precondition) -> DROP, narrow scope, or ISSUE_FIRST

Step 5 — Repo Context, Scope Split & Duplicate Check
  └─ Clean duplicate search (open & closed Issues/PRs) + single cohesive risk
     tier + fits target repo's maintainer conventions -> GO
```

## 5. Pre-Code 7-Question Kill-Switch (`no-slop-pr triage`)

Every candidate must pass all seven questions before you open a branch or edit code (automated by `no-slop-pr triage`):

1. **Real bug / real user pain?** Is this an observable defect hitting real users, or merely theoretical code symmetry, cosmetic trivia, or defensive speculation?
2. **Simple natural precondition?** List every non-default flag, config value, mode, platform, state, or multi-step sequence that must **all hold at the same time** (AND-chained) in `niche_preconditions`:
   - Put **each chained step in its own separate list item** — never collapse 3–4 chained steps into one compound string.
   - Do **not** concatenate independent OR-branches into one list.
   - Do **not** count ordinary runtime events (transient lock contention, network hiccups, normal restarts) as niche preconditions.
   - **Cold-Path Counter**: `>= 2` non-default preconditions without an endorsed third-party user issue -> `DROP` or `ISSUE_FIRST` (enforced by `COLD_PATH_PRECONDITIONS`).
   - **Delta-minimize** the reproduction: strip any step whose removal still reproduces the bug.
3. **Verified caller reachability on live `main`?** Can you cite an actual outermost-entrypoint-to-sink `file:line` chain (`verified`), AND confirm any gating feature flag or UI/CLI entry is enabled on `main`? (`unreachable` + `GO` is blocked by `UNREACHABLE_GO_CONTRADICTION`.)
4. **Unmistakable user-visible impact?** Does the bug cause a crash, wrong output, data loss/corruption, resource leak, security flaw, or broken workflow?
5. **Unambiguous fix direction, root-cause proof & complexity tier?**
   - Two-way loss asymmetry settled; zero breakage of working setups; no downstream parse-and-rewrite band-aid or class-shape over-engineering.
   - For core engine/state/concurrency/protocol modules, verify the **Defect -> Infection -> Failure chain** and falsify at least **2 competing hypotheses** with code or experiment evidence before coding.
6. **Worth the maintenance tax & `"Curious, how did you notice it?"` litmus?** Imagine a busy core maintainer asks *"Curious, how did you notice it?"*. Does this have a natural 1-hop mainstream user answer worth the ongoing code and test complexity?
7. **Minimal fix & deterministic test plan?** Can you name the exact minimal origin edit and a deterministic fail-to-pass test (zero `sleep` calls, single owning test file) that fails on base and passes after the fix?

> **`ZERO_SHIP_SUCCESS` mindset:** If an audit evaluates 5 candidates and drops all 5, that run **succeeded**. Never lower the bar to justify sunk research time.

## 6. Change Sizing: L1 / L2 / L3

Classify scope before opening a worktree:

| Tier | Scope | Policy & Required Rigor |
| --- | --- | --- |
| **L1** | `<= 35` net prod lines, localized origin fix, 0 invariant or public-contract changes | Direct `GO` if all 7 questions pass |
| **L2** | `36–70` net prod lines, focused cross-file state/error recovery, 0 public-contract changes | `GO` only with a 3–5 bullet Pre-Coding Invariant Ledger, all 6 reverse-edge checks verified, zero weakened existing tests, and strict dual-perspective review; check first whether it splits cleanly into a small refactor + tiny behavioral fix |
| **L3** | `> 70` net prod lines OR structural redesign, new feature, or public CLI/API/config/behavioral contract change | Always `ISSUE_FIRST` before coding (enforced by `no-slop-pr triage` via `L3_REQUIRES_ISSUE_FIRST`) |

## 7. Issue Endorsement Gate (`--issue-policy`)

Public GitHub issues can themselves be synthetic or AI-scanned cold paths. In `no-slop-pr run`, `--issue-policy` (or `run.issue_policy` in `.no-slop-pr.yml`) controls when a linked GitHub issue is allowed to lift the `COLD_PATH_PRECONDITIONS` cap (`> 1` chained niche precondition):

| Policy | Default For | Behavior |
| --- | --- | --- |
| `require-endorsement` | `oss-pr` | Lifts `COLD_PATH_PRECONDITIONS` **only** when the issue author or a commenter has GitHub `author_association` in `OWNER`, `MEMBER`, or `COLLABORATOR` (or when the operator explicitly vouches with `--confirmed-issue`). Unendorsed external issues stay under full cold-path skepticism. |
| `always-strict` | Opt-in high-rigor | Never lifts `COLD_PATH_PRECONDITIONS` from an issue URL alone; every candidate must satisfy `<= 1` niche precondition unless `--confirmed-issue` is explicitly passed. |
| `trust-issue` | `internal-dev` | Lifts `COLD_PATH_PRECONDITIONS` for any valid linked issue URL (suitable for internal issue trackers where teammates already triaged the ticket). |
