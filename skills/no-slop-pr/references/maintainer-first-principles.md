
# Maintainer First Principles

Checklists catch known mistakes. These seven laws cover the cases no checklist names: they explain why an experienced maintainer says "yes", "not now", or "no" within 30 seconds. When a rule elsewhere in this skill does not fit the situation, decide from here.

## 1. Code Is Permanent Rent

- **Maintainer's question**: Is the pain this removes worth reading, testing, and debugging this code for the next five years?
- **Why agents miss it**: Generating code feels free, so agents optimize for correctness in isolation instead of lifetime cost.
- **In practice**: `playwright#45139` was a real bug, yet the maintainer declined: "I would not want to add complexity over it." `playwright#45141` was declined because a one-condition problem was solved with extra permanent structure.
- **Rule**: Treat every new line, branch, field, and fixture as debt. Subtract first. Leave a harmless quirk alone when fixing it adds structural weight.

## 2. Keep the Blast Radius Smaller Than the Bug

- **Maintainer's question**: Does this repair the exact broken invariant, or wrap a load-bearing wall and hope?
- **Why agents miss it**: An outer `try/catch`, global filter, or constructor hook looks tidy locally, and the unrelated callers it alters go uncounted.
- **In practice**: `playwright#45206` put a broad catch around a shared timeout and step boundary to hide a trailing secondary error. That changed cleanup behavior for every external rejection.
- **Rule**: Fix at the narrowest origin. Never change a shared lifecycle boundary, constructor shape, or public contract to cure a narrower symptom.

## 3. Existing Behavior Is an Implicit Contract

- **Maintainer's question**: Someone in production relies on the quirk that looks inconsistent. Were the docs, history, and sibling helpers checked?
- **Why agents miss it**: Agents infer what ought to happen from code symmetry rather than from promises made to users.
- **In practice**: A stricter folder check can break legitimate cross-directory symlinks. A parse-and-rewrite of YAML can silently drop indentation, CRLF endings, and trailing blank lines that a sibling helper already preserves.
- **Rule**: Preserve untouched bytes, formats, and caller-visible semantics. Read `docs/`, `git log -L`, and sibling helpers before editing.

## 4. Let Irreversibility Decide Asymmetric Choices

- **Maintainer's question**: If this code guesses wrong, can the user undo it with one click, or is the data gone?
- **Why agents miss it**: Agents treat allow versus deny as a style choice and never compare the worst-case loss on each side.
- **In practice**: A corrupt state file found just before destructive garbage collection must stop the operation, because guessing "safe to delete" can wipe a live environment. A skipped recurring job runs again later; a skipped one-shot event is lost for good.
- **Rule**: Fail closed on destructive or irreversible actions. Stay tolerant on recoverable ones, and disclose small reversible trade-offs instead of building heavy guards for them.

## 5. Whoever Opens a State Must Settle It

- **Maintainer's question**: After a timeout, cancel, crash, or error, does every span, lock, process, and promise reach a terminal state?
- **Why agents miss it**: Unit tests mostly exercise successful completion and skip live timeouts, out-of-order turns, and teardown.
- **In practice**: A timeout that reports `unknown` but settles only on process exit hangs a live session forever. A stream that errors without a finish event leaves its telemetry span open. A test gate released outside `finally` deadlocks teardown.
- **Rule**: Trace every exit edge (success, error, cancel, timeout, duplicate, restart) and confirm deterministic cleanup on the live path.

## 6. The Contributor Pays the Verification Tax

- **Maintainer's question**: Can this be trusted in two minutes without running it? What proves it works, and what was not tested?
- **Why agents miss it**: Long prose and synthetic mocks look thorough but push the checking back onto the reviewer.
- **In practice**: The first question on `playwright#45139` was "Curious, how did you notice it?" A bug with no natural answer fails there. By contrast, one test that reads output from a still-open pipe proves live streaming at a glance.
- **Rule**: Use the shortest realistic non-mock proof. Cut filler, keep the PR text aligned with the final diff, and name unverified platforms.

## 7. Repair Promises; Do Not Seize Product Ownership

- **Maintainer's question**: Is this fixing something already promised to users, or making a design, security, or roadmap decision on the project's behalf?
- **Why agents miss it**: Agents read every unfinished feature or permission gap as a bug awaiting a unilateral PR.
- **In practice**: Guessing the permission rules of an unreleased feature usually fails, because the project may choose the opposite model. Some repositories formalize the split and close external patches that lack prior authorization (`pydantic-ai#18201`).
- **Rule**: Repair clear, already-promised invariants on shipped paths. If the fix depends on unreleased flags, policy, taste, or a new public API, align through an Issue first using the [feature Issue SOP](feature-issue-sop.md).

## 30-Second Human Check

Answer as a tired maintainer reading the thirtieth PR of the day:

1. **Why care right now?** Name the real user pain or broken promise, not a theoretical inconsistency.
2. **What could this break for someone who did nothing wrong?** Name the callers and setups that were checked.
3. **Will reading this feel like relief or homework?** If homework, cut the diff or the prose before pushing.

To score benefit against risk explicitly, use the `B×R` matrix in [bug-discovery-and-triage.md](bug-discovery-and-triage.md#risk-vs-reward-matrix-bxr).
