# Independent Review Protocol, PR Rubric & Issue Drafting Checklists

Use this guide when auditing a finished diff before pushing, scoring PR readiness, or drafting a high-signal Bug or Feature Issue.

---

## 1. Premise-Collapse `DROP` Circuit Breaker (Hard Rule)

Author sessions suffer from confirmation bias. Independent reviewers must enforce one rule above all others:

- **`DROP` is a first-class, high-value verdict.** Preserving maintainer goodwill and keeping rejection rates near zero is more valuable than salvaging a borderline PR.
- **No post-hoc rationalization**: if review discovers that the original headline user symptom is unreachable or false on real production entry points (for example, an upstream parser or hook strips the assumed input, or the test only triggers by hand-injecting arguments into a mid-layer helper), **return `DROP` immediately**.
- **Strictly forbidden**: downgrading a dead premise into a copy edit plus a fallback "defensive hardening" rationale to rescue sunk work. If a genuinely distinct defect was uncovered along the way, abort the current branch and restart triage from scratch.

## 2. Subtraction-First & Anti-Over-Engineering Ban on Reviewers

Reviewers can accidentally create slop too. Enforce subtraction before addition:

- **Anti-over-engineering ban**: NEVER ask an author to hoist local closure variables into new class fields, extract private helper methods, touch constructors, or add cross-handler hooks for "tidiness" when a 1–2 line condition inside the existing listener or branch closes the bug cleanly. Ask first: *"Can we delete this extra state/helper and solve it in 1–2 lines inside the existing handler?"*
- **Reject downstream rewrite bloat**: block patches that parse and rewrite serialized payloads (JSON/YAML/HTML) downstream on cold combinations when a clean origin fix does not exist.
- **Zero drive-by churn**: never demand unrequested multi-locale documentation updates, speculative helper abstractions, or sprawling edge-case fixture matrices that push a clean `S`-size fix out of budget.
- **Hard diff-bloat check**: inspect `git diff --stat` explicitly. If net production diff exceeds `~35` lines on a routine `L1` fix when a simpler truth-state check exists, OR net test diff exceeds `~90–100` lines, OR edits expand CI/E2E allowlists unnecessarily, flag it as blocking bloat and require trimming before `SHIP` / `APPROVE`.
- **Zero estimated post-edit scores**: NEVER substitute an "estimated" score or verdict (e.g., *"95/100 after edits"*) after changing production logic, control flow, or test assertions. Re-run independent verification on the actual final commit SHA (`no-slop-pr review` enforces `HEAD` SHA binding on receipts).

## 3. Dual-Perspective Review: Angle A + Angle B (and Lane Selection)

Run independent, fresh, read-only review from two contrasting perspectives (automated cross-model verification via `no-slop-pr review` or `no-slop-pr run`):

### Audit Lane Selection

- **Fast-Lane (strictly restricted)**: allowed ONLY for (a) time-sensitive external issues with an unambiguous main-path repro, (b) obvious user-visible fixes `<= ~25` net prod lines reproduced from the outermost entrypoint, or (c) 1:1 parity fixes mirroring a recent maintainer-merged fix. **Banned from Fast-Lane**: security/path/permission tightening, public-contract semantic changes, `L2` multi-file state/recovery fixes, or code-asymmetry leads without a 100%-repro user failure — those MUST run full Standard-Lane dual review.
- **Standard-Lane (default for self-discovered bugs, async/concurrency state machines, security/path guards, and core modules)**: run independent Angle A + Angle B review. If Round 1 only requests mechanical copy or test-trimming edits (never challenging premise reachability), re-verify locally; if substantive logic changed, re-run review on the updated commit SHA.

### Angle A — Code & Architecture Critic

Assume the patch hides a regression, solves a synthetic problem, or breaks a working setup:

1. **Premise, Entrypoint-to-Sink Trace & Risk Gate**: verify every hop from outermost real user trigger to the changed lines; reject same-trust-boundary defensive tightening; return `DROP` immediately if the headline symptom does not occur on real paths.
2. **Legitimate-Usage Breakage ("Who Does This Break?") & Caller Audit**: verify 3 real working setups (symlinks, env-var overrides, non-standard folders, documented `docs/` contracts) stay unbroken; verify no unintended public-contract change was bundled; verify downstream cleanup side effects on every new skip/filter/early return.
3. **Invariant Ledger & 6 Reverse Edges**: check every pre-coding invariant and all 6 reverse edges (cancel/timeout, duplicate/retry idempotency, out-of-order/race, partial-failure rollback, resource/handle leak, crash/restart/`--resume`), plus cross-platform/remote paths and origin-vs-symptom fix discipline.
4. **Diff Restraint, Immutable Tests & Zero-`sleep` Concurrency**: check `git diff --stat` against budget; challenge every new field, helper, or cross-handler hook; block ANY weakened/deleted/skipped existing test assertion; block ANY `sleep`/`setTimeout` timing waits in concurrency tests; verify reverting any new production branch breaks at least one assertion.
- **Verdict**: `DROP`, `FIX_FIRST`, or `SHIP`.

### Angle B — Strict Core Maintainer Reviewer

Adopt the lens of a busy core maintainer reviewing dozens of external PRs a day with zero patience for AI slop, repetitive prose, or dishonest checkboxes:

1. **30-second sniff test**: cite any padded, robotic, or repetitive sentences to cut.
2. **Code taste & subtraction check**: check `git diff --stat` first — is this lean enough to merge on sight (`<= ~35` net prod, `<= ~90` net test, zero drive-by doc churn)? Flag awkward signatures, bundled contract changes, speculative complexity, or redundant test cases.
3. **Truthfulness & Issue-PR consistency**: verify every checkbox and claim against actual evidence (especially "manually tested locally", OS/platform claims, and symbol names).
4. **Template completeness & Cold-Path check**: check `.github/pull_request_template.md` sections and ask *"Curious, how did you notice it?"*.
- **Output**: Merge Confidence (`1–10`), verdict (`DROP`, `REQUEST CHANGES`, or `APPROVE`), concrete edits, and the 2 sharpest follow-up questions a real maintainer would ask.

### Semantic Review Dimensions (Advisory)

| Rule | Author should be able to answer |
| --- | --- |
| `REV-MECHANISM` | What existing code did you consider, and does this replace it or sit beside it? |
| `REV-LAYER` | Why is this the right file, and who else benefits from fixing it here? |
| `REV-ROOT-CAUSE` | What failed, why did it fail, and which assertion proves it is fixed? |

These results are advisory. Claims without a verifiable citation are not reported as findings.

---

## 4. PR Standards, 4 Hard Vetoes & 100-Point Quality Rubric

> **Repo-Rule Precedence (Hard Rule)**: When a target repository's `AGENTS.md`, `CONTRIBUTING.md`, or `.github/pull_request_template.md` mandates stricter conventions (such as banning AI attribution footers, banning `Test plan` sections, or requiring ultra-short 30–120 word PR bodies), **the target repository's rules override the generic defaults below verbatim**.

### PR Description Standards
- Inspect 2–4 recent merged PRs first to match local tone and length.
- **Title**: conventional, plain, imperative (`fix(<scope>): <concise summary>`).
- **Signal-to-noise**: target ~350–550 English words (or shorter if the repo prefers terse PRs). State each fact once; never repeat the same edge case across Problem, What Changed, Why, and Risk.
- **What Changed + Why**: user-facing before/after, concise mechanism, and why rejected alternatives were worse.
- **Honest testing scope**: check "manually tested locally" ONLY if you actually ran the patched build; explicitly name which platforms/environments were NOT tested directly.
- **Risk & rollback**: concrete cost, blast radius, compatibility, and rollback path (e.g., *"A plain revert backs it out."*).

### 4 Hard Veto Lines (Any Hit = Automatic Reject / `DROP`)
1. Collapsed or synthetic premise, missing entrypoint-to-sink proof, same-trust-boundary tightening without a cross-boundary threat, post-hoc rationalization, or missing required linked Issue (`Fixes #N`).
2. Any failing local gate or CI check (`no-slop-pr check`, format, lint, typecheck, tests).
3. Unresolved regression, legitimate-usage breakage (symlinks, env overrides, documented contracts), or privacy/secret leak (local home paths, emails, credentials, private IDs).
4. Dishonest testing claims or AI-slop padding (false manual-test checkboxes or bloated repetitive prose).

### 100-Point Quantified PR Rubric

Pass bar: **`0` vetoes + no `DROP` + `>= 85 / 100` + Angle A `SHIP` + Angle B `APPROVE` (Merge Confidence `>= 8/10`)** — for `L2` (`36–70` net prod) require **`>= 90 / 100` and `>= 9/10`**.
- **Non-host OS / closed-binary calibration (anti-inflation rule)**: when the patched code targets a non-host OS runtime or external closed-source binary that physically cannot be run live locally, score `Patched build run live = 0/10` honestly (`effective_max = 90`, never inflate other rows). Provided a real protocol/stdio harness or zero-mock integration test proves the production boundary AND the `Testing` section honestly discloses the non-live scope, the calibrated bar is **`>= 82 / 90`**.

| Dimension | Max | Criteria |
| --- | ---: | --- |
| **1. Problem Signal** | 20 | Passes 5-step risk tree (real premise/trust boundary, real impact, low maintenance tax) + first-hand repro + 0 duplicates + aligned Issue |
| **2. Diff Discipline** | 20 | `<= 35` net prod & `<= 90` net test = 20 pts (`36–70` prod or `91–120` test = 14 pts; `> 70` prod or `> 120` test without pre-approval = trim/block); 0 unrelated file churn |
| **3. Verification Hardness** | 25 | Patched build run live (+10) + zero-mock core harness (+5) + red-before-fix full-branch regression test (+5) + full repo changed-file gate green (+5) |
| **4. Cross-Platform & Risk Honesty** | 15 | Cross-platform/remote/edge coverage (+5) + concrete risk & rollback (+5) + honest disclosure of tested vs. untested environments (+5) |
| **5. Maintainer Readability** | 20 | Concise prose, 100% template alignment, zero AI-speak; scored by independent Angle B maintainer review (10-point score x 2) |

### Post-Submission Conflict (`DIRTY`) Rule
Whenever an open PR becomes conflicting, inspect the conflicting upstream commit(s) **before** rebasing. If upstream already solved the underlying bug — especially in the opposite design direction — do not rebase into a rejection; close gracefully with a short note referencing the upstream commit/PR.

---

## 5. High-Signal Bug Issue Checklist

**Filing order (anti-sniping)**: for a clear, low-controversy `L1` bug fix on repos requiring a linked issue, finish local implementation, checks, and review *first*, then file the Issue and open the linked PR (`Fixes #N`) promptly. For features, `L3` changes, or ambiguous trade-offs, always file the Issue first and wait for alignment.

### Pre-Flight (All 4 Required)
1. Duplicate audit across open and closed issues and PRs.
2. Verified on latest release or `origin/main` (exact version, runtime, OS/arch, `main` short SHA).
3. Matched `.github/ISSUE_TEMPLATE/` and `CONTRIBUTING.md` verbatim.
4. Real live or zero-mock reproduction (never static reading alone; narrow impact to observed facts).

### 6-Part Bug Issue Anatomy (~350–550 English words excluding code blocks)
1. **Scoped title**: `[Bug]: <Component> <exact broken behavior> <trigger condition>` (12–18 words, zero vague words like "broken").
2. **Concrete environment**: app/package version, `main` short SHA, runtime version, OS + CPU arch.
3. **Summary (2–3 sentences)**: trigger -> immediate failure -> concrete effect. Zero praise or filler intros.
4. **Minimal steps to reproduce**: numbered `1. 2. 3.` from a clean starting state with exact commands or actions.
5. **Observed vs. Expected + sanitized raw evidence**: strict separation of facts from hypotheses; tight fenced text logs/output (never screenshots of plain text); 2–4 verified impact bullets with zero speculation.
6. **Root cause & restrained proposed direction**: 3–4 numbered steps citing verified `file:line` paths and symbols, plus a 1–2 sentence direction naming the key invariant (save full patches for the PR).

### 8-Point Bug Issue Pre-Publish Gate
- [ ] Duplicate check clean across open & closed issues and PRs
- [ ] Reproduced live or via zero-mock run on latest release / `main`
- [ ] Exact match with `.github/ISSUE_TEMPLATE/`
- [ ] Full environment versions + `main` commit SHA included
- [ ] Observed facts strictly separated from root-cause hypotheses; every symbol verified
- [ ] Impact 100% verified with zero overclaiming
- [ ] Raw evidence sanitized (zero private paths, usernames, emails, or real private IDs)
- [ ] Concise, zero AI-speak, zero decorative emoji headings

---

## 6. High-Signal Feature Issue Checklist (Always Issue-First)

Use for any new capability, extension point, schema addition, `L3` structural change, or UX/contract change with design trade-offs. Always align before writing implementation code.

### Pre-Flight (All 5 Required)
1. Duplicate and overlap audit (link related non-duplicate issues and state the boundary in one line).
2. Verified in current `main` code, CLI flags, settings, and docs that the capability does not already exist.
3. Verified concretely why existing extension points or APIs cannot cleanly work around the gap.
4. Matched `.github/ISSUE_TEMPLATE/feature_request.*` and `CONTRIBUTING.md` verbatim.
5. Inspected recent accepted and `not_planned` feature issues to align with maintainer architectural direction.

### 6 Laws of Feature Issues (~280–550 English words)
1. **One cohesive mechanism per issue** — zero bundled wish-lists.
2. **Lead with current behavior and concrete friction** — include what you checked; avoid *"it would be nice if..."*.
3. **Frame low maintenance tax and zero opt-out blast radius** — show how the design reuses existing plumbing, validation, and distribution channels.
4. **Minimal contract sketch (6–12 lines) + 3–5 lifecycle invariants** — cover updates, disable/removal fallback, validation reuse, and preserving existing flows without dictating internal code structure.
5. **Compare 2–3 realistic alternatives honestly** — explain trade-offs neutrally and link related issues.
6. **Zero pressure, zero buzzwords, zero self-promotion** — use neutral placeholders, avoid hype words, and make clear you are waiting for alignment before opening a PR.

### 7-Point Feature Issue Pre-Publish Gate
- [ ] Duplicate check clean; related issues cross-linked with clear boundary
- [ ] Verified feature does not already exist and cannot be cleanly worked around
- [ ] Single cohesive scope (zero bundled wish-list items)
- [ ] Exact match with `.github/ISSUE_TEMPLATE/` headings, title prefix, and labels
- [ ] Concrete contract sketch + lifecycle invariants included
- [ ] Realistic alternatives compared honestly + maintainer burden addressed
- [ ] ~280–550 English words, zero AI-speak, zero self-promotion, zero private leaks
