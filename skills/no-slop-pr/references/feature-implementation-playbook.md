
# Feature Implementation Playbook

Goal: turn an approved feature Issue into a PR that can merge without the maintainer finding a missing layer, a silently wrong number, or an untested claim.

**Scope**: features that passed the Authorization Gate in the [feature Issue SOP](feature-issue-sop.md). Bug fixes stay on the standard flow in [SKILL.md](../SKILL.md).

**Budget**: use the feature tier instead of the bug-fix line caps. Its limits are listed under Stage 3 of [SKILL.md](../SKILL.md#stage-3-zero-token-hard-floor-no-slop-pr-check).

```sh
no-slop-pr check --tier feature --base origin/main
```

Stricter explicit repository caps still apply. Never label a feature `L1` or `L2` to change how it is judged. Independent review, the hard vetoes, and human approval are unchanged.

## 1. Architecture Alignment Card

Read one or two sibling features end to end, then fill in every row before writing line 1.

```text
Approval:      <comment or assignment URL>; shape: <one line>; policy read at <main SHA>
Anchors:       <sibling file:line>, <sibling file:line>; differs in <what, why>
Layers:        CLI, dispatch, core, storage, network, UI, docs, generated: <file or n/a>
State commit:  final at <file:line>; the new check runs before it, at <file:line>
Conventions:   errors, locks, i18n, storage + version, registry: <helper or file each>
Non-goals:     <what a reviewer might expect that this PR will not do>
Budget:        <production / test lines for this slice>; at 2x, stop and re-slice
```

- **Layers**: search for a sibling's name and account for every hit. Registry and dispatch tables often have no compiler check, so a missed entry ships silently.
- **State commit**: a check that runs after state is committed cannot protect it. If the check cannot run first, move it or return to the Issue.
- **Non-goals**: add no config key, abstraction, or second provider that no acceptance criterion requires.

### Reuse or Isolate?

Decide per component:

| If the component | Choose | Cost accepted |
| --- | --- | --- |
| Shares data, owner, and lifecycle with an existing path | Reuse: extend that option or helper (`playwright#45040`, `pydantic-ai#5907`) | Wider blast radius, so run the sibling's tests too |
| Uses another account, credential, or trust boundary | Isolate: own client and cache, off by default | Some duplicated plumbing |
| Reads records another source already provides | Reuse: one cache, one unique key | Must fit the existing format |
| Overlaps a feature `main` already ships | Reuse: add only the missing part | The separate model is dropped |

## 2. Single PR or Stacked Slices?

| Situation | Ship as |
| --- | --- |
| Very small change (about 60 lines or fewer) | Single PR; check whether the repository has a fast lane |
| One end-to-end behavior, up to ~400 production lines | Single PR with the command, its side effect, tests, and docs |
| Several behaviors, each safe to land without the next | Stacked PRs: one behavior and one branch each, with the order stated in every body (`uv#23960`) |
| One slice has a release constraint | Stack it last so the rest can land |
| A slice works only after a later one lands | Combine them into one PR |
| Part depends on an open design question | Defer that part to the Issue |
| Near 1,000 added lines without a maintainer agreeing to the size | Stop and split (`ripgrep#2483` was closed at +1206) |

**Never ship an amputated vertical slice.** A user who has only this PR must see working behavior or nothing: no command, flag, or doc that leads nowhere. Missing one output path is the usual cause; `prometheus#19711` initially missed the fanout appender and merged after rework.

Rebase instead of merging the base branch in, so history stays linear.

## 3. Failure Behavior and Tests

Keep parsing, dedupe, and totals pure. Reach the network, clock, filesystem, and subprocesses through the seam the sibling already uses, so tests can force every failure.

Stop on any path that submits, counts, bills, overwrites, or deletes. Degrade only when the output itself says the result is partial or stale. Copy this table, delete rows that cannot happen, and write one test for each row that stays:

| Failure | Required behavior | Test asserts |
| --- | --- | --- |
| Remote: mixed or changed account | Stop | Error; nothing submitted |
| Remote: incomplete pagination | Stop | Error; no partial total |
| Remote: success status with no rows | Stop | Not reported as zero usage |
| Remote: count cap, byte cap, or timeout reached | Stop | Error; no truncated result |
| Local: corrupt or old-version cache | Stop; migrate only with a tested migration; never auto-delete | Error names the file; file untouched |
| Local: state read before the lock and used after it | Re-read under the lock | Two processes released together agree on one result |
| Local: zero new rows | Still sync metadata | Metadata file updated |
| Local: submit or write conflict | Stop; never fall back to the old cache | Error; nothing submitted |
| Local: selected item unusable | Show the error; never substitute another | The other item's value never appears |
| Either: same record from two sources | Count once by unique key | Total equals the single-source total |

Do not stop at the remote rows. Local state is where fail-open bugs tend to survive, because approval discussions focus on the network.

- **Zero `sleep`**: use barriers, channels, deferred promises, or a fake clock. For a cross-process race, have both processes signal readiness, then release them together.
- **Fixture minimum**: two accounts, one record present in two sources, one unusable selection.
- **Red check**: delete each stop branch once and confirm its test fails.
- **Every flag on every output path**: list all callers of the code that consumes the flag, then run one end-to-end test per path, from the real command to the real side effect.

## 4. Live Smoke Check, Bounds, and Redaction

Mocks hide volume. A single heavy account can exceed a default timeout or byte cap that every unit test passes.

1. **Run once on the heaviest dataset that is safe to use**: read-only, with the account owner's approval, nothing submitted. Record rows, bytes, and wall time. If this is not possible, say so under "Not Verified".
2. **Bound both count and bytes**: a 200-item cap still permits 1 GB when each item is 5 MB. Prefer a size the source declares; otherwise use the measured peak plus headroom.
3. **Lock the scale into CI**: generate a synthetic fixture with the observed row count and size, never real rows. Make caps injectable so the over-limit test stays small.
4. **Attach before-and-after numbers for hot paths**: profile, allocations, syscalls, or peak memory.
5. **Redact error chains like any other output**: HTTP client errors may print the full URL, query string included. Strip it before wrapping or logging (`.without_url()` in Rust's `reqwest`), and treat tokens and headers the same way.
6. **Prove redaction with a sentinel**: put `SENTINEL_SECRET` in the query string, then force a connect error, a timeout, and an HTTP error status. Assert that it is absent from the display text, the debug text, and every nested cause.

## 5. Compatibility, Rollback, and PR Body

- **Opt-in**: a new source, network call, or submission stays off until enabled. Test that output without it matches `main`.
- **Rollback**: give isolated state its own file and version field so older releases ignore it. Turning the option off must leave nothing to repair.
- **Existing contracts**: change defaults, namespaces, or historical totals only with explicit approval and a migration test.

Keep the body at ~250–450 words, under the repository's own template headings if it has them. Both verification sections are mandatory.

```markdown
<What a user can now do, and whether it is off by default. 1–2 sentences.>

Fixes #N   (or: Relates to #N; remaining: <criteria not met>)

- **Design**: <approved shape and link; sibling followed; what is isolated and why>
- **On failure**: <3–6 conditions, each marked stop or labeled degrade>
- **Rollback**: <how to turn it off; what stays on disk>

### Verified
- `<command>`: <result>
- Live run: <rows, bytes, wall time, date>

### Not Verified
- <exact scenario>: <why>; if it breaks, <who is affected and what they see>
```

- `Fixes #N` means every acceptance criterion is met. If the PR covers only part of the Issue and a bot requires a closing keyword, ask for a narrower Issue.
- Docs and help text claim only what the code does.

## 6. Responding to Review: Blocker vs Nit

The bar is better code health, not perfection. This table covers feedback from maintainers and bots; the CLI's own severity field is described in the [review rubric](review-and-pr-rubric.md#blocker-vs-nit).

| Finding | Class | Action |
| --- | --- | --- |
| Wrong result, contract break, fail-open, or security problem | Blocker | Fix now, with a test |
| Docs or PR body claim more than the code does | Blocker | Fix the code or cut the claim |
| Maintainer questions the shape or layer | Blocker | Stop coding, settle it in the thread, then change it |
| Unresolved bot thread on the current head | Blocker until answered | Fix it or reply with evidence, then resolve it |
| Maintainer pushes simplifications to the branch | Accept | Pull and keep them |
| Small, reversible trade-off | Nit | Disclose it in the PR body; leave the code |
| Improvement to code outside this diff | Nit | Decline here and offer a separate Issue |

## 7. Re-Check Gate (Right Before Opening the PR)

```bash
git fetch origin
git diff <pre-flight-sha>..origin/<base> -- ':(icase)*contributing*' '*AGENTS.md' '*CLAUDE.md' .github/
gh issue view <N> -R <owner>/<repo> --json state,labels,assignees,comments
gh pr list -R <owner>/<repo> --state all --search "<capability>"   # for a fork, also search its upstream
git diff --stat origin/<base>...HEAD                               # compare with the card's budget
git rev-list --merges --count origin/<base>..HEAD                  # must print 0
no-slop-pr check --tier feature --base origin/<base>
```

- [ ] Policy, AI rules, and thresholds re-read today; the Issue is still open and still authorized
- [ ] No new duplicate; if `main` now covers most of the feature, ship only the missing part
- [ ] Every changed file maps to an acceptance criterion; zero bundled fixes
- [ ] Every failure row has a passing test; every new flag is tested on every output path
- [ ] Live run recorded or listed under "Not Verified"; sentinel test passes
- [ ] Every claim in the PR body, docs, and help text is true of this exact commit
- [ ] A human has approved the final diff and PR text
