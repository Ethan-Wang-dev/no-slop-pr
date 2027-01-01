
# Independent Review Protocol, PR Rubric & Issue Drafting Checklists

Use this guide when auditing a finished diff before pushing, scoring PR readiness, drafting an Issue, or diagnosing a run that could not converge.

---

## 1. Premise-Collapse `DROP` Circuit Breaker (Hard Rule)

Author sessions suffer from confirmation bias. Independent reviewers enforce one rule above all others:

- **`DROP` is a first-class, high-value verdict.** Maintainer goodwill is worth more than salvaging a borderline PR.
- **No post-hoc rationalization**: if review finds that the headline symptom is unreachable on real production entry points, **return `DROP` immediately**. Typical signs are an upstream parser that strips the assumed input, or a test that triggers only by injecting arguments into a mid-layer helper.
- **Strictly forbidden**: downgrading a dead premise into a copy edit plus "defensive hardening" to rescue sunk work. If a distinct defect surfaced along the way, abort the branch and restart triage.

## 2. Subtraction-First & Anti-Over-Engineering Ban on Reviewers

Reviewers can create slop too:

- **Anti-over-engineering ban**: never ask an author to hoist local variables into class fields, extract private helpers, touch constructors, or add cross-handler hooks for tidiness when a 1–2 line condition in the existing branch closes the bug.
- **Reject downstream rewrite bloat**: block patches that parse and rewrite serialized payloads (JSON/YAML/HTML) downstream on cold combinations.
- **Zero drive-by churn**: never demand unrequested multi-locale docs, speculative abstractions, or sprawling fixture matrices.
- **Hard diff-bloat check**: inspect `git diff --stat`. On a routine `L1` fix, flag as blocking a net production diff above `~35` lines when a simpler check exists, a net test diff above `~90–100` lines, or an unnecessary CI/E2E allowlist expansion. Judge approved features against `check --tier feature` instead.
- **Zero estimated post-edit scores**: never substitute an estimated verdict after changing production logic, control flow, or assertions. Re-run verification on the final commit SHA (`no-slop-pr review` binds receipts to the `HEAD` SHA).

## 3. Dual-Perspective Review: Angle A + Angle B

Run independent, fresh, read-only review from two contrasting perspectives.

### Audit Lane Selection

- **Fast-Lane**: allowed only for (a) time-sensitive external issues with an unambiguous main-path repro, (b) obvious user-visible fixes `<= ~25` net prod lines reproduced from the outermost entrypoint, or (c) 1:1 parity with a recent maintainer-merged fix.
- **Standard-Lane (dual review)**: required for security, path, or permission tightening, public-contract changes, `L2` fixes, approved features, async or concurrency state machines, core modules, and code-asymmetry leads without a fully reproducible user failure. It is also the default for self-discovered bugs.
- If Round 1 requests only mechanical copy or test trimming, re-verify locally. If logic changed, re-run review on the updated commit SHA.

### Angle A — Code & Architecture Critic

Assume the patch hides a regression, solves a synthetic problem, or breaks a working setup:

1. **Premise and risk gate**: verify every hop from the outermost user trigger to the changed lines, and reject same-trust-boundary tightening.
2. **Legitimate usage and caller audit**: verify that 3 real working setups stay unbroken, no public-contract change was bundled, and every new skip, filter, or early return has safe downstream cleanup.
3. **Invariant Ledger and 6 reverse edges**: cancel/timeout, duplicate/retry idempotency, out-of-order/race, partial-failure rollback, resource leak, and crash/restart/`--resume`. Also check cross-platform paths and origin-vs-symptom discipline.
4. **Diff restraint and tests**: challenge every new field, helper, or hook. Block any weakened, deleted, or skipped assertion and any `sleep`/`setTimeout` wait in concurrency tests. Verify that reverting each new production branch breaks at least one assertion.

**Verdict**: `DROP`, `FIX_FIRST`, or `SHIP`.

### Angle B — Strict Core Maintainer Reviewer

Adopt the lens of a busy maintainer with no patience for padding or dishonest checkboxes:

1. **30-second sniff test**: cite robotic or repetitive sentences to cut.
2. **Code taste**: is the diff within its tier budget and lean enough to merge on sight? Flag awkward signatures, bundled changes, and redundant test cases.
3. **Truthfulness**: verify every checkbox, platform claim, and symbol name against actual evidence.
4. **Template and cold-path check**: confirm that the PR template is complete and that the bug has a natural discovery story.

Angle B returns a verdict, the five `scores`, any vetoes and blocking issues, and the non-blocking suggestions described next.

### Blocker vs Nit

| Source | Field | Effect |
| --- | --- | --- |
| Angle A | `findings[]` with `severity: "blocker"` (the default when omitted) | Must be fixed; can trigger `FIX_FIRST` |
| Angle A | `findings[]` with `severity: "nit"` | Printed with `[nit]`; never blocks `SHIP` or triggers `FIX_FIRST` |
| Angle B | Vetoes and blocking issues | Must be resolved |
| Angle B | `nits`, `subtraction_suggestions` | Advisory; never added to a blocking list |

Use `blocker` for wrong behavior, broken contracts, missing proof, false claims, or over-budget bloat. Use `nit` for taste. An author may decline any nit without another review round.

### Controversy Transparency Banner

A passing final round can hide an argument. The CLI prepends a banner to `pr-draft.md` and to the human-readable review output (`format_review_human`) whenever **any** round had:

- `caller_reachability` other than `"verified"`
- a `DROP` or `FIX_FIRST` verdict
- a veto or blocking issue
- dissent between reviewers, or a low score

The banner is for the human approver. Read it before signing off, even when the last round passed.

### Semantic Review Dimensions (Advisory)

| Rule | Author should be able to answer |
| --- | --- |
| `REV-MECHANISM` | What existing code did you consider, and does this replace it or sit beside it? |
| `REV-LAYER` | Why is this the right file, and who else benefits from fixing it here? |
| `REV-ROOT-CAUSE` | What failed, why did it fail, and which assertion proves it is fixed? |

Claims without a verifiable citation are not reported as findings.

---

## 4. PR Standards, 4 Hard Vetoes & 100-Point Quality Rubric

> **Repo-Rule Precedence (Hard Rule)**: when a target repository's `AGENTS.md`, `CONTRIBUTING.md`, or PR template sets stricter conventions (such as banning AI attribution footers, banning `Test plan` sections, or requiring very short PR bodies), **its rules override the defaults below verbatim**.

### PR Description Standards

These defaults apply to bug fixes. Features use the template in the [implementation playbook](feature-implementation-playbook.md#5-compatibility-rollback-and-pr-body).

- Inspect 2–4 recent merged PRs first to match local tone and length.
- **Title**: conventional, plain, imperative (`fix(<scope>): <concise summary>`).
- **Length**: ~350–550 English words, or shorter if the repo prefers terse PRs. State each fact once.
- **What changed and why**: user-facing before/after, concise mechanism, and why rejected alternatives were worse.
- **Honest testing scope**: check "manually tested locally" only if the patched build actually ran. Name the platforms that were not tested.
- **Risk and rollback**: concrete cost, blast radius, compatibility, and rollback path.

### 4 Hard Vetoes (Any Hit = Automatic Reject)

1. Collapsed or synthetic premise, missing entrypoint-to-sink proof, same-trust-boundary tightening without a cross-boundary threat, post-hoc rationalization, or a missing required linked Issue.
2. Any failing local gate or CI check (`no-slop-pr check`, format, lint, typecheck, tests).
3. Unresolved regression, legitimate-usage breakage, or a privacy or secret leak (local home paths, emails, credentials, private IDs).
4. Dishonest testing claims or AI-slop padding.

### 100-Point Angle B Rubric

The reviewer fills a `scores` object with exactly these keys. Python sums `score_total` deterministically and ignores any total the model supplies.

| Key | Max | What earns the points |
| --- | ---: | --- |
| `signal` | 20 | Real premise and impact, first-hand repro, no duplicates, aligned Issue |
| `scope_correctness` | 20 | Right layer, within the tier budget, no unrelated churn, no broken contract |
| `verification` | 25 | Patched build run live, zero-mock core proof, red-before-fix regression test, full changed-file gate green |
| `risk_honesty` | 15 | Cross-platform and edge coverage, concrete risk and rollback, tested vs. untested environments disclosed |
| `readability` | 20 | Concise prose, complete template, no AI-speak. `null` when readability cannot be assessed |

**Calibration and pass bars.** Missing evidence lowers `effective_max`; it never justifies inflating another row.

| `effective_max` | When | L1 bar | L2 / feature (non-L1) bar |
| ---: | --- | ---: | ---: |
| `100` | Full evidence | `85/100` | `90/100` |
| `90` | No live run; `calibrated_reason` of at least 15 characters required | `82/90` | `86/90` |
| `80` | `readability: null` | `68/80` | `72/80` |
| `70` | Both of the above | `64/70` | `67/70` |

Use the no-live-run calibration only when the patched code targets another OS or an external closed-source binary that cannot run locally, a real protocol harness or zero-mock integration test proves the production boundary, and the PR discloses the gap.

A PR passes with zero vetoes, zero blocking issues, no `DROP` or `FIX_FIRST` from either angle, and a score at or above its bar. An outer workflow or automated ship mode may enforce stricter bars, such as `88/100` or `84/90`.

### Post-Submission Conflict (`DIRTY`) Rule

When an open PR becomes conflicting, inspect the conflicting upstream commits **before** rebasing. If upstream already solved the bug, especially in the opposite design direction, close gracefully with a short note referencing the upstream change.

---

## 5. High-Signal Bug Issue Checklist

Goal: a maintainer understands the bug in under 60 seconds and can confirm the reproduction.

**Filing order**: for a clear, low-controversy `L1` fix on a repository that requires a linked issue, finish implementation, checks, and review *first*. Then file the Issue and open the linked PR (`Fixes #N`) right away, which avoids a long window for competing drive-by PRs. For `L3` changes or ambiguous trade-offs, file first and wait for alignment.

### Pre-Flight (All 4 Required)

1. Search open and closed issues and PRs by error text, module name, and core symbols.
2. Confirm the bug on the latest release or `origin/main`.
3. Read `.github/ISSUE_TEMPLATE/` and `CONTRIBUTING.md`, including required labels and language.
4. Reproduce it live or with zero-mock minimal code, never from static reading alone. If testing disproves part of the hypothesis, narrow the claim to what was observed.

### 6-Part Anatomy (~350–550 English words, excluding code blocks)

Keep every top-level template field verbatim and place parts 2–6 inside its body.

1. **Scoped title**: `[Bug]: <Component> <exact broken behavior> <trigger condition>`, 12–18 searchable words, nothing vague like "broken".
2. **Environment**: app version, `main` short SHA, related CLI or runtime version, OS + CPU architecture.
3. **Summary (2–3 sentences)**: trigger -> immediate failure -> concrete effect.
4. **Minimal steps**: numbered from a clean starting state, with exact commands or UI actions.
5. **Observed vs. expected + raw evidence**: one tight fenced block of sanitized logs, a record, or state transitions, never a screenshot of text. Replace real identifiers with placeholders such as `<uuid>` or `<pid>`. List 2–4 verified impact bullets.
6. **Root cause and restrained direction**: 3–4 numbered steps citing `file:line` and symbols, then 1–2 sentences naming the key invariant and boundary cases. Close with a low-pressure offer to open a small PR, and save the patch for that PR.

### 8-Point Pre-Publish Gate

- [ ] Duplicate search clean across open and closed issues and PRs
- [ ] Reproduced on the latest release or `main`
- [ ] Template matched exactly
- [ ] All versions and the `main` SHA included
- [ ] Facts separated from hypotheses; every symbol verified
- [ ] Impact limited to verified behavior
- [ ] Evidence sanitized (zero private paths, usernames, emails, or real IDs)
- [ ] Concise; no praise, filler, emoji headings, or deep nesting

---

## 6. Feature Issues: 7 Laws (Always Issue-First)

[feature-issue-sop.md](feature-issue-sop.md) owns the full procedure. When reviewing a draft, confirm that it satisfies each law:

1. One mechanism per Issue
2. Current behavior and friction first
3. Existing mechanism reused
4. Historical contract anchored
5. 2–3 shapes offered, non-goals stated
6. Failure contract stated
7. Acceptance runnable, alternatives compared

Reject a draft that skips the pre-flight or the 7-point gate. After maintainer authorization, review the code against the [feature implementation playbook](feature-implementation-playbook.md), and score it at the non-L1 bar in Section 4.

---

## 7. Stuck Diagnostic Package

When `no-slop-pr run` escalates after `max_rounds`, it writes `stuck-diagnostic.json` and `stuck-diagnostic.md` alongside `escalation-summary.md`. Generation is deterministic and uses no LLM call. `RunState.schema_version` remains `1`.

| `route` | What it signals | Sensible next move |
| --- | --- | --- |
| `direction_divergence` | The rounds disagree about what the right fix is | Settle the direction with a human or an Issue before more coding |
| `complexity_stuck` | The direction holds, but the change is too large or tangled to converge | Shrink the scope, split the change, or reclassify it as `L3` |
| `rule_false_positive` | A rule appears to be blocking a sound change | Have a human inspect the rule and evidence; never bypass the gate silently |

| Field | Content |
| --- | --- |
| `schema_version`, `run_id` | Identify the package format and the run |
| `route`, `route_reason` | The selected route and why it was chosen |
| `repro_locked` | Whether the reproduction was locked |
| `attempts` | What was tried |
| `suspect_locations` | Where to look next in the code |
| `next_action_options` | Choices for the human or outer workflow |
| `slice_context` | Always `null` in v0.6; an extension slot for future multi-slice orchestration |

Read the package before raising `max_rounds`. Another round without new information usually repeats the same failure.

---

## 8. Receipt Verification (`no-slop-pr verify`)

`verify` validates review receipts, including those produced by an outer workflow.

| Config key | Default | Effect |
| --- | --- | --- |
| `max_dup_check_age_minutes` | `15.0` | Maximum accepted age of the live duplicate check |
| `require_feature_branch` | `false` | On `main`/`master`, `false` gives an `ON_DEFAULT_BRANCH` warning and `true` makes it an error |
| `require_distinct_session_ids` | `false` | When `true`, requires the recorded session IDs to be distinct |

Eight receipt fields are optional and ignored when absent:

| Field | Notes |
| --- | --- |
| `session_ids` | Identifies the sessions behind the receipt |
| `stage_timestamps` | `stage15_completed_at`, `stage4_completed_at`, `live_dup_checked_at` |
| `live_dup_conflicts` | Conflicts found by the live duplicate check |
| `effective_max` | `100` or `90` only; the `80` and `70` calibrations apply to Angle B scoring, not to this field |
| `calibrated_reason` | At least 15 characters, required when `effective_max` is `90` |
| `audit_flags` | Flags raised during the audit |
| `invariant_ledger` | The pre-coding invariants |
| `reverse_edges_checked` | The reverse edges that were verified |

Run the duplicate check last, immediately before `verify`, so that it is still fresh when a human approves the push.

Receipts may use `FIX_FIRST` or `FIX`; both block with `VERDICT_FIX`. When filling in `verify --template`, replace `head_sha`, `checked_at`, both `session_ids`, and every `stage_timestamps` value with real data. Pass `--ai-used yes|no` (and `--pr-body-file` when disclosure applies) to `verify`.
