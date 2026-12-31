# Author Shift-Left Anti-Pattern Rules (Hard Cap: <= 10 Rules)

Goal: When independent reviews or upstream maintainers block a PR, trace **why the author made that mistake** and shift prevention left to before coding — without accumulating bloated checklists or vague slogans.

## 3-Question Rule-Promotion Gate (Anti-Bloat Filter)

Only promote a review lesson into a durable author rule if it passes ALL THREE checks:

1. **Cross-task transferable**: strip away specific file and function names — could an author make the exact same class of mistake in another module or repository? (One-off file trivia does NOT belong here.)
2. **Concrete & checkable action**: does it specify an exact check or invariant you can verify before finishing (not vague advice like "check edge cases" or "write clean code")?
3. **Empirically triggered + budget-capped**: backed by at least one real review block or maintainer rejection. Keep the active list strictly **`<= 10` rules** — before adding a new rule, merge or retire a weaker one.

---

## 10 Active Shift-Left Prevention Rules (Read Before Editing Code)

1. **Check `git log -L` / `git log -n 5 -p` before editing any existing guard, filter, or retry loop**
   - *Why authors fail*: seeing a skipped branch, early return, or one-shot reset and "fixing" it without knowing a prior commit deliberately added that guard for a concurrency or ordering bug.
   - *Rule*: before changing any existing guard, filter, or retry path, run `git log -n 5 -p` on those lines so you never reintroduce a previously fixed race (such as re-queuing pending items across an approval boundary or breaking idempotence on duplicate events).

2. **Never invent a bug from code asymmetry alone (outside-in only)**
   - *Why authors fail*: spotting asymmetric cleanup or checks between two functions and treating the asymmetry as a bug even when normal execution paths already clear all user-visible state.
   - *Rule*: state a 1–2 step natural user workflow and one unmistakable user-visible failure BEFORE writing code; if the failure requires a 3–4 step rare chain or is masked by the normal path in sensitive code, stop and `DROP` it.

3. **Budget new tests up front (`<= ~80–90` net lines, zero per-provider loops)**
   - *Why authors fail*: equating longer test files with higher rigor, causing maintainers to strip half the test diff or reject the PR for test bloat and slow CI.
   - *Rule*: extend the single existing owning test file using existing helpers, assert each behavioral invariant once on one realistic case (never loop identical contracts across 4–5 providers/adapters), and keep net test diff tight.

4. **Separate verified facts from hypotheses in every public draft**
   - *Why authors fail*: leaking internal scratchpad terminology (`mutation testing`, internal checklist names) or unverified causal guesses ("could happen after sleep/wake") into public Issues and PRs.
   - *Rule*: every causal claim in an Issue or PR must point to verified `file:line` source code or observed output; strip all internal workflow jargon and state explicitly what was vs. was not verified locally.

5. **Audit async reverse edges, settlement lifecycles & CI timing budgets before finishing**
   - *Why authors fail*: testing only the happy fix path, mapping a live-connection timeout to an `unknown`/unconfirmed state whose settlement only runs on process exit (hanging live sessions), leaving deferred test gates outside `finally`, or picking tight local timeouts (`1s`/`2s`) that flake on slower CI runners.
   - *Rule*: explicitly verify (a) late or out-of-order completion from a previous turn/session (gate unqualified completion events with the owning active ID), (b) duplicate boundary events (idempotence), (c) legitimate same-ID resume, (d) same-tick follow-up side effects whenever changing sync mutations to async IPC and the full settlement lifecycle before mapping errors to `unknown` (gate on connection closure), (e) releasing every deferred test gate in `finally` before teardown/dispose, and (f) generous OS process spawn/`waitFor` timeouts (`>= 5s–10s`) without `sleep` polling.

6. **Read the module's own docs/specs, sibling helpers & neighboring tests before editing (Read-Before-Write)**
   - *Why authors fail*: treating one source file in isolation as truth — "fixing" a documented public API contract, re-inventing a lossy YAML/text serializer when a sibling helper already preserves bytes/CRLF/anchors, or ignoring how neighboring tests structure sub-cases.
   - *Rule*: before changing any public behavior, structured-text/YAML/config serializer, or test suite, read (a) official `docs/` and inline contracts, (b) closed historical issues and **sibling helpers in the same repo** (reuse existing byte-preserving, alias-expanding, and decoded-map patterns instead of lossy rewrites), and (c) nearest sibling tests so granularity matches local precedent. When editing structured text, YAML, or Markdown, preserve untouched body, indentation, CRLF/LF line endings, and trailing block-scalar newlines byte-for-byte, expand YAML aliases before mutating anchors, and check decoded maps for `<<:` merge keys.

7. **Split distinct problems and risk tiers at triage — never bundle into one Issue/PR**
   - *Why authors fail*: spotting two related-looking defects across two modules (for example, an undisputed traversal bug and a core public visibility/actionability contract) and bundling both into one PR "for completeness", causing maintainers to close the entire PR over the disputed piece.
   - *Rule*: one Issue / PR = one cohesive problem inside one risk tier. If two fixes live in different subsystems or touch different public contracts, split them up front so each stands or falls on its own merits.

8. **Trace downstream cleanup side effects whenever adding a skip, filter, or early return**
   - *Why authors fail*: adding an upstream filter or early return and testing only minimal empty fixtures, missing downstream cleanup logic (such as clearing stale fields or resetting flags) that previously ran unconditionally on the non-skipped path.
   - *Rule*: for every newly skipped item or early-returned branch, read its downstream consumer line by line to see which mutations or cleanups no longer run, and include a realistic non-empty payload/fallback input in the regression test.

9. **Never tighten same-trust-boundary validation or path guards without proving in-app reachability and zero symlink/config breakage**
   - *Why authors fail*: copying a stricter path-containment or symlink-rejection helper from module A into module B as "defensive hardening" without verifying whether real app callers can pass untrusted input or whether local user symlinks and env overrides rely on the looser behavior.
   - *Rule*: before adding or tightening any path, symlink, or input-rejection guard, prove (a) a real in-app caller chain crosses a genuine trust boundary (not a synthetic unit-test argument), and (b) rejecting the input breaks zero legitimate host configurations (such as symlinked data dirs or custom env-var paths); otherwise `DROP` the candidate.

10. **Prove fix direction on asymmetries & enforce a hard diff-bloat circuit breaker before review**
    - *Why authors fail*: (a) resolving an A-vs-B code asymmetry in the stricter direction by reflex even when product loss favors the looser direction (for example, dropping an incoming event on a stopped worker loses the event permanently, whereas routing it through the start gate preserves delivery); (b) letting a planned 15-line fix quietly balloon into a 70-line parser rewrite or a 200-line test matrix covering low-probability permutations.
    - *Rule*: (a) on every asymmetry bug, write one sentence comparing "tighten B" vs. "relax A" by user loss; if unsettled in docs or git history, file an Issue first instead of guessing. (b) Lock a pre-coding diff budget (default `<= 35` net prod lines, `<= 80–90` net test lines). If implementation exceeds 2x the planned prod budget or `> 120` net test lines, STOP and trim down to a minimal truth-state patch before running review.

---

## Core Mechanism, Layer & Root-Cause Anti-Patterns

- **Parallel mechanism:** adding a second way to do something the codebase already does, without retiring the first.
- **Fix at the symptom's address:** patching the caller that reported the failure while other callers still reach the same fault.
- **Silenced failure:** catching, defaulting or skipping so the error disappears while its cause remains.
