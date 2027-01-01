
# Feature Issue SOP

Goal: get one concrete design approved or rejected before any code exists. A maintainer should be able to see the gap, the proposed shape, what happens on failure, and how little there will be to maintain.

## Scope

Use this for any new capability, plugin or API extension point, schema addition, or workflow change with design trade-offs.

```sh
no-slop-pr triage --kind feature --idea "<capability, current gap, proposed shape>"
```

A feature can never return `GO`: the CLI blocks it with `FEATURE_REQUIRES_ISSUE_FIRST`. `ISSUE_FIRST` is the expected result and means "continue with this document". `DROP` still means stop.

## Pre-Flight (All 5 Before Drafting)

1. **Policy and adoption bar.** This is the cheapest check, so do it first. Read the latest `CONTRIBUTING.md`, `AGENTS.md`, and feature request template, and note the `main` SHA.
   - A ban on agents or AI-written text ends the run here.
   - For a new built-in integration, look for a published popularity threshold. Record the number, UTC date, and link (`gh api repos/<owner>/<repo> --jq .stargazers_count`). If no bar is published, link other users asking for the same thing. Below the bar, build a plugin, extension, or fork.
   - Thresholds can appear or change while work is in flight, so read them again before coding and before the PR.
2. **Duplicates and overlap.** Run `gh issue list` and `gh pr list` with `--state all --search "<term>"` for the capability, config key, and adjacent terms. If the project is a fork, search its upstream too. State the boundary with each related hit in one line.
3. **Gap on current `main`.** Check code, flags, settings, and docs. Then try the best workaround with existing options, pipes, hooks, or extensions, and write down exactly what it cannot do. No stated gap, no Issue.
4. **Non-goals and past decisions.** Read the non-goals docs, changelog, and 5–8 closed feature requests, both accepted and rejected. Do not filter on `not_planned`, since rejections are often closed as `completed`. Drop the idea if maintainers have already ruled it out.
5. **Feasibility spike.** Test the core assumption with a throwaway script on every target platform, Windows included. `cli/cli#9695` was declined because the process's working directory was the directory being renamed. For a suspected data gap, reproduce it on real data first.

## 7 Laws of High-Signal Feature Issues

Laws 2–7 are also the body order wherever the repository's template leaves room.

1. **One mechanism per Issue.** A maintainer cannot approve half an Issue. Split loosely related requests.
2. **Current behavior and friction first.** Write 2–3 sentences on what happens today, then the repeatable friction, then one line on what was checked. Explain each unfamiliar tool or format in one clause with a link. `ripgrep#2842` added only 21 lines and was still closed; the maintainer wrote, "You didn't give a link or explain anything."
3. **Reuse an existing mechanism.** Name the plumbing, validation, and distribution channel the design extends, or say what was searched and why nothing fits. State that users who do not opt in see no change.
4. **Anchor to the historical contract.** Cite the doc, changelog entry, or closed Issue that defines today's behavior, and say whether the proposal preserves it or asks to change it. Never present deliberate behavior, such as a reserved namespace or frozen historical totals, as a bug.
5. **Offer 2–3 shapes and state non-goals.** Give each invocation shape one line in the repository's own naming, with at least one extending an existing entry point. Recommend one and ask the maintainer to choose. `playwright#45040` proposed a new event and merged as an option on the existing one. List what the feature will not do, and include a mockup if CLI or UI output changes.
6. **State the failure contract.** Say who owns each record, what makes it unique, and whether each failure stops or degrades:

   ```text
   Default:     off until the user opts in
   Owner:       the signed-in account; a multi-user source requires --account
   Unique key:  (account_id, event_id); the same record in two sources counts once
   Remote:      mixed accounts, missing page, status without rows -> stop
   Local:       corrupt or old-version cache -> stop, name the file and the fix
   Conflict:    stop and submit nothing; never fall back to the old cache
   Removal:     disabling restores the previous behavior; nothing to repair
   ```

   Two gaps are common. A shared gateway without an owner check lets one person submit everyone's records, and a second cache without a shared unique key counts records twice.
7. **Make acceptance runnable, compare alternatives, then stop.**
   - Write each criterion as "run X, see Y". Example: run `tool usage --client acme` on a two-account source; see exit code 1, a request for `--account`, and nothing submitted.
   - Above roughly 400 production lines, add a slice plan in which each slice can land alone.
   - For data features, include one minimal redacted record. Never attach a database, credentials, prompts, or headers.
   - Compare 2–3 real alternatives in one line each, then say that no PR will be opened before approval.

Keep the whole Issue within ~280–550 English words, sketches included. If it runs over, cut prose before the failure contract.

## Authorization Gate (Before Line 1 of Code)

```sh
gh issue view <N> -R <owner>/<repo> --json state,labels,assignees,comments
```

| Repository signal | Coding may start when |
| --- | --- |
| A bot closes PRs without prior authorization (`pydantic-ai#18201`) | The Issue is assigned to the contributor. Use assignment even where a comment or label might also count |
| Outside work is limited to `help wanted` | The Issue has that label |
| No written rule | A maintainer approves this specific shape in a comment |
| `needs-design`, `needs-decision`, or similar | Not while the label is on, even with a working prototype |

Silence, reactions, and support from other users are not approval. If the maintainer picks a different shape, update the Issue before coding. Ask who will write it, because some teams prefer to implement approved features themselves.

Once authorized, continue with the [feature implementation playbook](feature-implementation-playbook.md).

## Text Red Lines

- No praise, filler openings, hype words, or decorative emoji headings.
- No self-promotion. Use neutral placeholder names in sketches.
- No private paths, emails, usernames, or workspace identifiers.

## 7-Point Pre-Publish Gate

- [ ] **Policy**: AI use allowed; adoption numbers dated and linked; template headings, title prefix, and labels matched
- [ ] **Duplicates**: open and closed Issues and PRs searched today, including the upstream of a fork
- [ ] **Gap**: absent on current `main`; workaround tried; spike passed on every target platform
- [ ] **Shape**: one mechanism; reuse named; historical contract cited; 2–3 shapes; non-goals listed
- [ ] **Failure contract**: owner, unique key, and stop or degrade for remote, local, and conflict cases
- [ ] **Acceptance**: every criterion reads "run X, see Y"; slice plan if large; sample data redacted
- [ ] **Text**: within the word budget; terms explained; alternatives compared; red lines clear; a human has approved the final wording
