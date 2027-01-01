<div align="center">

# no-slop-pr

<p><strong>English</strong> · <a href="README.zh-CN.md">简体中文</a></p>

**Maintainers block AI slop PRs. We ship PRs with zero AI slop.**

A zero-dependency **Code CLI + Agent Skill** toolkit (`v0.6.0`) for shipping minimal, verified pull requests, step by step or in one local closed-loop run.

[![CI](https://github.com/Ethan-Wang-dev/no-slop-pr/actions/workflows/ci.yml/badge.svg)](https://github.com/Ethan-Wang-dev/no-slop-pr/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab.svg)
![Zero deps](https://img.shields.io/badge/deps-0%20%28stdlib%20only%29-2ea043.svg)
[![llms.txt](https://img.shields.io/badge/llms.txt-agent--ready-6e5494.svg)](llms.txt)
<br>
[![Maintainer merged PRs](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/Ethan-Wang-dev/no-slop-pr/main/stats/badge-maintainer.json)](https://github.com/search?q=is%3Apr+is%3Amerged+author%3AEthan-Wang-dev+-user%3AEthan-Wang-dev+-repo%3Alegeling%2Fawesome-codex-pet&type=pullrequests)
[![Stars of repos merged into](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/Ethan-Wang-dev/no-slop-pr/main/stats/badge-stars.json)](https://github.com/search?q=is%3Apr+is%3Amerged+author%3AEthan-Wang-dev+-user%3AEthan-Wang-dev+-repo%3Alegeling%2Fawesome-codex-pet&type=pullrequests)
[![Community merged PRs](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/Ethan-Wang-dev/no-slop-pr/main/stats/badge-community.json)](https://github.com/Ethan-Wang-dev/no-slop-pr/tree/main/stats)

<sub>Community counts come only from people who opted in through an issue. No marker is ever added to a PR body.</sub>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/demo-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/demo-light.svg">
  <img alt="no-slop-pr v0.6.0 Blueprint Bug-to-PR closed-loop factory: accepts --issue (GitHub URL, sanitized and endorsement-gated) or --brief (bug.md for local dev and self-audit); runs 1. Triage (7-Q kill-switch and endorsement gate; DROP early with 0 worktree) -> 2. Isolate and Repro (off-repo worktree, fail-to-pass Red with SHA-256 lock) -> 3. Minimal Fix (fresh short session, Red to Green, any coding CLI) -> 4. 0-Token Check (base config lock, declarative ai_policy, advisory budgets, anti-cheat, protected paths, opt-in --verify-repro) -> 5. Blind Review (heterogeneous model, verify receipt, SHIP), with fresh-session bounded retry (at most 2 rounds, else escalate to human) looping FAIL and FIX FIRST back to Minimal Fix, and producing a Verified Branch + pr-draft.md while stopping before git push with checkpoint --resume" src="assets/demo-light.svg" width="900">
</picture>

Rules distilled from the author's full external PR workflow: [82 merged external code PRs](https://github.com/search?q=is%3Apr+is%3Amerged+author%3AEthan-Wang-dev+-user%3AEthan-Wang-dev+-repo%3Alegeling%2Fawesome-codex-pet&type=pullrequests) across 9 open-source repos (660.5k★ combined)

<sub>Metrics reflect the author's end-to-end external PR workflow from which these rules were extracted (not outcomes from installing the CLI alone): 81/82 landed in 4 days (87.8h, Dec 28–31, 2026; 1 earlier in Oct 2026) · 89.1% merge rate · per-PR end-to-end median 75.3 min cold-start (IQR 63–94, mean 85.4, N=10) / 53.3 min scoped (IQR 33–67, N=21) · maintainer open-to-merge median 67.1 min (fastest 9.5 min, N=81).</sub>

<sub>For AI agents: read <a href="llms.txt"><code>llms.txt</code></a> for exact flags, config keys, exit codes, and trust boundaries, or install the bundled <a href="skills/no-slop-pr/SKILL.md">Agent Skill</a>.</sub>

</div>

## 10-Second Start

**Hand it to your Coding Agent (recommended, 1 line):**

```text
Read https://raw.githubusercontent.com/Ethan-Wang-dev/no-slop-pr/main/llms.txt and follow it to ship a clean PR (or audit this repo).
```

**Or install in 1 line:**

```sh
npx skills add Ethan-Wang-dev/no-slop-pr              # Agent Skill
pipx install git+https://github.com/Ethan-Wang-dev/no-slop-pr.git  # Code CLI
```

Zero-install CLI: `uvx --from git+https://github.com/Ethan-Wang-dev/no-slop-pr.git no-slop-pr --version`

<details>
<summary>Prefer running the CLI manually? Expand full commands</summary>

Requires Python 3.10+ (standard library only, zero third-party runtime dependencies) and `git` in `PATH`. `run`, `triage`, and `review` also use local `claude`, `codex`, or `gemini` CLIs, your own `--cmd`, or `--print-prompt` (for `triage`/`review`) to paste into any chat model.

With `uvx`, prefix any command below with `uvx --from git+https://github.com/Ethan-Wang-dev/no-slop-pr.git`.

**Setup helpers**

```sh
# Optional: starter .no-slop-pr.yml + safe git pre-push hook
no-slop-pr init --hook

# Install the Agent Skill offline from the bundled Python package
# (writes .agents/skills/no-slop-pr/, SKILL.md + 8 playbooks)
no-slop-pr init --skill

# Print a copy-pasteable AGENTS.md / CLAUDE.md workflow block
no-slop-pr init --agent
```

The Skill works with Claude Code, Codex, Gemini CLI, Cursor, and similar agents.

**Option A: one-command Blueprint closed loop (`no-slop-pr run`, updated in `v0.4.1`)**

```sh
# Local dev / self-discovered bug (trusted TaskBrief .md or .json)
no-slop-pr run --brief bug.md --profile internal-dev \
  --coder-agent claude --coder-model <coder-model> \
  --reviewer-agent codex --reviewer-model <reviewer-model> \
  --repro-cmd "pytest tests/test_parser.py -k test_empty_env" \
  --test-cmd "pytest tests/test_parser.py"

# External GitHub Issue (untrusted, sanitized, endorsement-gated, never auto-pushes)
no-slop-pr run --issue https://github.com/<owner>/<repo>/issues/<n> --profile oss-pr \
  --coder-agent codex --coder-model <coder-model> \
  --reviewer-agent claude --reviewer-model <reviewer-model>

# Inspect the resolved plan without creating a worktree or running agents
no-slop-pr run --brief bug.md --dry-run --coder-model <coder-model> --reviewer-model <reviewer-model>

# Resume an interrupted run from its off-repo checkpoint
no-slop-pr run --resume /path/to/state-dir
```

**Option B: standalone 4-stage loop (`triage` -> `check` -> `review`)**

```sh
# Stage 1 (pre-code): kill weak or unreachable ideas BEFORE branching or coding
no-slop-pr triage --mode contributor --idea "parse_config crashes on empty env value via cli.py:48"
# Maintainers auditing their own repo:
no-slop-pr triage --mode maintainer --idea "temp lockfile leaks when worker cancels in runner.py:112"

# Stage 2 (minimal fix + deterministic tests, guided by the Skill) -> Stage 3 (zero-token floor)
no-slop-pr check --base origin/main
no-slop-pr check --base origin/main --draft pr-body.md --json

# Stage 4 (cross-model review; check already ran, so pass --skip-check)
no-slop-pr review --skip-check --base origin/main --author-model <your-model>
```

No local agent CLI? Pass `--print-prompt` to `triage` or `review` and paste the prompt into any model.

**Receipts from any other reviewer (`no-slop-pr verify`)**

`verify` is the receipt contract layer. `review` and `run` build and verify receipts automatically. `verify` stays available for receipts written by any other reviewer:

```sh
no-slop-pr verify --template > /tmp/review-receipt.json
no-slop-pr verify --receipt /tmp/review-receipt.json
```

**Exit codes**

| Command | `0` | `1` | `2` |
| --- | --- | --- | --- |
| `run` | `completed` (local `pr-draft.md` ready, never pushed) or `--dry-run` | `dropped`, `failed`, or `escalated` (`130` on `SIGINT`) | Usage, config, git, intake, pipeline, or agent error |
| `triage` | `GO` (all policy guards pass) | `ISSUE_FIRST`, `DROP`, or a policy contradiction block | Empty/missing idea, invalid `--issue-url`, missing CLI, timeout, malformed JSON, bad `--cmd`/`--model`, files changed during triage, config/git/usage error |
| `check` / `verify` | `PASS` | Gate `FAIL` (`check --verify-repro` exits `130` on `SIGINT`, `143` on `SIGTERM`, `129` on `SIGHUP`) | CLI usage, config, or git error |
| `review` | `SHIP` and verify/check pass | `FIX_FIRST`, `DROP`, or a verify/check failure (`--verify-repro` exits `130`/`143`/`129` on `SIGINT`/`SIGTERM`/`SIGHUP`) | Missing or placeholder `--author-model` (checked before any agent runs), missing CLI, timeout, malformed JSON, bad `--cmd` quoting or `--model`, unusable receipt location, files changed during review, config/git/usage error |

**Trust boundary:** `triage` and `review` JSON outputs are self-declared by the model CLI. They are not cryptographically attested. Treat `triage` and `review` as skeptical judgment filters, and treat `check` plus the `run` harness guards (SHA-256 repro lock, protected paths, base-branch config lock) as the deterministic floor.

</details>

## Why AI-written PRs get closed

Writing code with AI is now nearly free. Reviewing it is not. Recent empirical evidence shows how quickly low-signal AI PRs erode maintainer trust:

- **46.41% of AI-generated bug-fix PRs are rejected** across the [AIDev](https://arxiv.org/abs/2602.09185) dataset (932,791 agent PRs across 116,211 repos; Copilot, Devin, Cursor, Claude), driven by wrong or incomplete fixes, CI/test failures, incomplete generation, and unwanted low-priority changes ([arXiv:2606.13468](https://arxiv.org/abs/2606.13468)).
- **Maintainer-flagged "AI slop" PRs are overwhelmingly additive, usually closed within 3 days**, and disclose AI use upfront in **only 14%** of cases ([arXiv:2611.15159](https://arxiv.org/abs/2611.15159)).
- Across **294 open-source repos (>2M PRs and issues)**, the influx of AI submissions coincided with an **18.18% drop in merge rates for one-time external contributors** ([arXiv:2607.04003](https://arxiv.org/abs/2607.04003)).
- Major projects have already put up hard defenses—from mandatory AI disclosure and line-by-line human comprehension with permanent bans on low-quality AI PRs ([Ghostty `AI_POLICY.md`](https://github.com/ghostty-org/ghostty/blob/main/AI_POLICY.md)) to bots that sweep every 10 minutes and auto-close unapproved external non-doc PRs ([pydantic-ai `pr-guard.yml`](https://github.com/pydantic/pydantic-ai/blob/main/.github/workflows/pr-guard.yml)).

### 4 Failure Modes Maintainers Reject — and What `no-slop-pr` Checks Before Push

| Failure Mode | Why Maintainers Close It | What `no-slop-pr` (`v0.5.0`) Actually Runs Locally |
| --- | --- | --- |
| **1. Unverified / speculative fixes** | Synthetic multi-step edge cases or unreachable mid-layer "defensive hardening" with no real entrypoint reproduction waste triage time. | `triage` runs a pre-code 7-question kill-switch (caller reachability, AND-chained niche precondition cap, `L1`/`L2`/`L3` sizing; `DROP` / `ISSUE_FIRST` before coding); `run` enforces the Issue Endorsement Gate (`run.issue_policy`) and SHA-256 repro-first Red lock; `check --verify-repro --kind fix` verifies changed tests fail without the fix (`REPRO_NOT_SENSITIVE` exits `1`). |
| **2. Bloated diffs & over-engineering** | Unrequested refactors, new abstractions, and giant test fixtures cost more to review than rewriting from scratch. | `check` reports `prod`/`test`/`generated`/`pure_renames` line budgets (advisory warnings by default under `budget.enforce: warn`, blocking per explicit cap or `budget.enforce: block`, plus `UNALLOWED_DOC_CHANGES` under `oss-pr`); `review` (and `L2` Angle B strict-maintainer audit in `run`) challenges over-engineered fixes and diff bloat before push. |
| **3. Ignoring repo rules, AI policy & leaks** | Skipping `CONTRIBUTING.md`/`AI_POLICY.md`, missing required AI disclosure, tripping banned trailers, or leaking secrets and local paths triggers instant rejection. | `check` / `review` load declarative `ai_policy:` from `<base>:.no-slop-pr.yml` (`contribution`, `disclosure`, `location`, `description`, `trailer: notice\|allow\|deny`), emit base-ref `AI_POLICY_POINTER` pointers (`path:line`), verify `--pr-body-file` disclosure (`AI_DISCLOSURE_FOUND` / `AI_DISCLOSURE_MISSING`), and block secrets, local home paths, and `.no-slop-pr.yml` tampering (`CONFIG_CHANGED_IN_DIFF`). |
| **4. Collisions, weakened tests & unverified PRs** | Duplicating existing PRs, weakening/skipping tests, or pushing half-baked branches turns maintainers into unpaid CI runners. | The bundled Agent Skill's [external-issue playbook](skills/no-slop-pr/references/external-issue-playbook.md) checks open/closed PR collisions before coding; `check` blocks weakened/deleted/skipped tests (`WEAKENED_EXISTING_TEST`, `TEST_SKIP_OR_ONLY_ADDED`) and flaky sleeps (`FLAKY_SLEEP_IN_TEST`); `verify` binds review receipts to the live `HEAD` SHA; `run` stops locally with `pr-draft.md` and never auto-pushes. |

## What Maintainers Actually Wrote

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/maintainer-wall-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/maintainer-wall-light.svg">
  <img alt="Whiteboard sticky-note wall of 6 verbatim review comments from real merged external PRs across orca, layerfs, multica, and claude-mem (3 human maintainers, 3 official team review accounts), plus a proof strip covering 82 merged external code PRs across 9 repos (660.5k★ combined, 89.1% merge rate) including playwright, puppeteer, and openidea" src="assets/maintainer-wall-light.svg" width="900">
</picture>

<sub>Verbatim public GitHub maintainer comments on real open-source PRs shipped with the <code>no-slop-pr</code> workflow.</sub>
</div>

## Built for Two Audiences (and Local Dev)

- **Contributors (`--profile oss-pr --mode contributor`)**: hunt real bugs, kill weak ideas before coding, and pass `check` and cross-model `review` before `git push`.
- **Maintainers (`--mode maintainer`)**: run the same Skill + CLI on your own repository to surface async races, silent failures, state leaks, and boundary crashes, then produce tiny, review-ready PRs.
- **Local everyday bug fixes (`--brief bug.md --profile internal-dev`)**: get repro-first Red locking, isolated worktrees, bounded retries, and a local `pr-draft.md` without `oss-pr` line-count caps.

## How the 4-stage loop works

```text
1. Triage before coding        7-question kill-switch; DROP costs no worktree
2. Repro-first minimal fix     isolated worktree, failing test locked by SHA-256, Red -> Green
3. Zero-token hard floor       check: diff budget, test integrity, secrets, config lock
4. Cross-model review          L1 fast / L2 dual auto-routing, with an Angle B maintainer audit
   Output: verified local branch + pr-draft.md. Never auto-pushes.
```

`no-slop-pr run` executes the whole loop. You can also call `triage`, `check`, `review`, and `verify` separately. The bundled 9-file [Agent Skill](skills/no-slop-pr/SKILL.md) teaches your coding agent the same workflow through `SKILL.md` and 8 reference playbooks.

### Architecture

The code is a strict 3-layer acyclic DAG (`Layer 2 -> Layer 1 -> Layer 0`), enforced via AST inspection in [tests/test_architecture.py](tests/test_architecture.py).
It has zero circular imports, zero upward edges, zero function-body internal imports, and zero third-party runtime dependencies.

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/architecture-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/architecture-light.svg">
  <img alt="no-slop-pr v0.6.0 3-layer acyclic DAG architecture: Layer 2 (CLI and Commands: cli.py and commands/{run, triage, gate, review, init}.py) imports down into Layer 1 (Deterministic Engines and Blueprint: pipeline/{runner, state, guards, hydrate, handoff, usage, repro_verify}, intake/{github, brief, sanitize}, checks/{engine, diff, hygiene, ai_policy}, verify, agent_runner, formatting) and Layer 0 (Zero-Dep Core: models.py, git_ops.py, config.py, prompts.py), backed by AST-enforced acyclicity, zero third-party dependencies, the 9-file bundled Agent Skill, and off-repo atomic checkpoints" src="assets/architecture-light.svg" width="900">
</picture>
</div>

## Why not X?

| Tool | Role & where it runs | What it checks |
| --- | --- | --- |
| `peakoss/anti-slop` | Maintainer-side GitHub Action | Rejects low-signal PRs after arrival (size, templates, metadata, contributor history) |
| `duriantaco/skylos` | Local CLI & PR gate | Multi-language AST scanner for dead code, deleted/skipped tests, security issues, hallucinated packages, and secrets |
| `miqdadbadjuber/anti-slop` / `dmmulroy/anti-slop` | Agent rulebook / TS Oxlint rules | Filters generic AI UI/copy (`miqdadbadjuber`) or low-signal TS/JS AST patterns (`dmmulroy`) |
| AI PR review bots (e.g., CodeRabbit, Greptile, Cursor Bugbot, GitHub Copilot review) | Post-PR review comments | Model-generated feedback on a diff that is already open as a PR. Features vary by product, and they can run alongside `no-slop-pr` |
| **`no-slop-pr`** | **End-to-end Code CLI + Agent Skill, before `git push` (contributors, maintainers & local dev)** | Pre-code `triage` for bugs and features, 9-file bundled Agent Skill, local Blueprint closed-loop `run` (worktree, SHA-256 Repro-First Red lock, endorsement gate, bounded cross-model fix/review), deterministic zero-token floor (`check`), and `HEAD`-bound cross-model `review` |

## Known Limitations

- **Static checks cannot judge intent or necessity.** `triage` and `review` exist for that. `check` also has known blind spots, documented in the eval reference below and kept as tests.
- **Agent outputs are self-declared.** `triage`, `review`, and `run` results are not cryptographically attested, and the model family check relies on declared model ids (`--author-model` / `--coder-model` and `--reviewer-model` / `reviewer_model`).
- **Coders can fail.** If a complex bug is not reproduced or fixed within `max_rounds`, `run` escalates with a preserved worktree and `escalation-summary.md`. Unreleased (`v0.6`): it also writes `stuck-diagnostic.json` and `stuck-diagnostic.md` without calling a model, and names one of three routes: `direction_divergence`, `complexity_stuck`, or `rule_false_positive`.
- **Reviewers can be wrong.** They can stamp `SHIP` on a weak patch or flag a fine change. In early live trials, the agent reviewer stamped `SHIP` on real PRs that maintainers closed without merging because it lacked context. Prompts now force step-by-step precondition extraction and caller reachability first, and `run` stops locally before `git push`.
- **Mandatory doc files trip `oss-pr`.** Repos that require a doc file in every diff (e.g. a test registry markdown) fail with `UNALLOWED_DOC_CHANGES`. Use `checks.ignore_paths` or `budget.allow_doc_changes`.
- **`--verify-repro` is not a sandbox.** Detached worktrees execute PR-branch code and share the repository's `.git` directory. Use it only with code you are willing to run locally, or inside an isolated container/VM. Process-group cleanup is POSIX-only and cannot reap a grandchild that calls `setsid()`.
- **Import boundaries (`boundaries:`) are delta-only and finite.** No auto-inferred layers, dynamic `import()`, computed `require()`, path aliases, or transitive dependency resolution. JS/TS relative specifiers match as written, and a file renamed from outside `from` into `from` compares against `old_path`.
- **Semantic review (`REV-*`) is advisory only.** Base-repo context searches exact identifiers from added lines, so a duplicate mechanism under a different name may be missed. Ungrounded claims are quarantined to `unverified` and never alter `verdict`, `passed`, or exit codes.

## Non-Goals

- Replacing your coding agent, IDE, or issue tracker
- Auto-pushing or auto-merging pull requests without human review
- Proving semantic test equivalence, runtime correctness, or cryptographic model authorship

## Found a bypass?

If your agent slips past a check, [open an issue](https://github.com/Ethan-Wang-dev/no-slop-pr/issues/new) with a minimal diff snippet. Confirmed bypasses go straight into `eval/` as regression cases or documented blind spots.

## Roadmap

- **Shipped in `v0.6.0`**: `triage --kind`, `check --tier feature`, `.changeset/*.md` `meta` classification, optional receipt fields and opt-in `verify` keys, a five-dimension Angle B rubric with non-blocking nits, a Controversy Transparency Banner, a zero-LLM stuck diagnostic, `verify` `FIX_FIRST` support / full `--template` / `--ai-used` / `--pr-body-file` / `--verify-repro` with explicit `not_checked` status and unchecked-check warnings, 3 new skill references (9-file skill pack), and 53-case eval suite.
- **Shipped in `v0.5.1`**: optional delta-only import boundaries (`boundaries:` / `CHK-IMPORT-BOUNDARY` for Python AST, Go, JS/TS, Rust, with relaxation warnings and native-gate notices), three strictly advisory semantic review dimensions (`REV-MECHANISM`, `REV-LAYER`, `REV-ROOT-CAUSE`) with deterministic `git show` citation grounding and JSON-per-line base context, Skill pre-coding guidance sync, and 48-case eval suite. See [CHANGELOG.md](CHANGELOG.md).
- **Shipped in `v0.5.0`**: declarative `ai_policy:` (contribution, disclosure, human-written description, and notice-by-default trailers), advisory default line budgets with per-key explicit blocking and `check --budget-exempt`, opt-in `--verify-repro` reverse test reproduction (with `--allow-untrusted-exec` guard in `review`), `commands/run.py` bare-resume cap fix, and 44-case eval suite. See [CHANGELOG.md](CHANGELOG.md) for upgrade notes.
- **Shipped in `v0.4.1`**: pre-hydration without LLM calls, compact stage handoffs, a token/USD ledger with resumable budget stops, L1/L2 review routing, the Angle B audit, Round 2 coder escalation, `check --tier`, line-anchored AI trailer patterns, `tests/` fixture classification, latest-comment intake, and worktree setup commands.
- **Shipped in `v0.4.0`**: the `no-slop-pr run` closed-loop pipeline (off-repo worktree, SHA-256 Red lock, bounded cross-model fix/review, verified `--resume`, Issue Endorsement Gate, prompt-injection sanitization, `run:` policy in `.no-slop-pr.yml`) and the expanded 6-file Agent Skill (`SKILL.md` + 5 reference playbooks).
- **Shipped in `v0.3.0`**: `no-slop-pr triage` (pre-code 7-question kill-switch + `--mode contributor|maintainer`), the bundled open-source Agent Skill (`skills/no-slop-pr/`), and `no-slop-pr init --skill` / `--agent`.
- **Next (planned)**: JS/TS aliased sleep detection (beyond single-line `setTimeout` regex), a reusable composite GitHub Action for one-line PR workflows, a PyPI release (`uvx no-slop-pr` / `pipx install no-slop-pr`), and an empirical benchmark report on unseen external PRs (beyond the synthetic `eval/` contract suite).

## Deep Technical Reference

Agents should start with [llms.txt](llms.txt). Contributors to this repo should read [AGENTS.md](AGENTS.md). Everything else is below.

<details>
<summary><code>run</code> pipeline details, flags, Issue Endorsement Gate &amp; resume contract</summary>

`no-slop-pr` pairs the bundled 9-file Agent Skill (`skills/no-slop-pr/`) with five workflow CLI commands (`run`, `triage`, `check`, `review`, `verify`) plus `init`. `run` is the deterministic + agentic Blueprint pipeline:

```text
Intake & Sanitize -> Triage -> Isolated Worktree -> Repro-First Red Lock
-> Minimal Fix Green -> Deterministic Check -> Cross-Model Review
-> Bounded Retry (<= 2) -> Local PR Draft (never auto-pushes)
```

**Pipeline behavior**

- **Two first-class inputs**: local trusted `TaskBrief` files (`--brief bug.md` or `.json`, for everyday dev and maintainer self-audits) and public GitHub Issue URLs (`--issue https://github.com/<owner>/<repo>/issues/<n>`).
- **Prompt-injection sanitization & Issue Endorsement Gate**: `--issue` inputs are unconditionally marked `untrusted`, stripped of invisible/bidi/tag Unicode controls and HTML/Markdown comments fail-closed, wrapped in `<untrusted_issue_data>`, and kept separate from local repo contracts. Under `run.issue_policy: require-endorsement` (default for `oss-pr`), an issue only lifts `COLD_PATH_PRECONDITIONS` when the issue author or a commenter has GitHub `OWNER`, `MEMBER`, or `COLLABORATOR` association (or when you pass `--confirmed-issue`).
- **Protected-path & SHA-256 repro locks**: untrusted runs block edits to `run.protected_paths` (`.github/workflows/`, `.github/actions/`, `.git/`, hooks, `.no-slop-pr.yml`, `.mcp.json`, agent config dirs/files). The Repro phase proves Red on unmodified base and SHA-256 locks reproduction files (supporting `--repro-file <path>`) so Fix rounds cannot weaken or delete the failing test unless `--allow-repro-edit` is explicitly passed.
- **Configurable policy & verified resume**: configure `run.issue_policy`, `run.max_rounds` (`1..5`, default `2`), and `run.protected_paths` in `.no-slop-pr.yml` (loaded from `<base>`), or override with `--issue-policy`, `--max-rounds`, `--skip-triage`, `--skip-repro`, `--dry-run`, and `--confirmed-issue`. Every phase checkpoints off-repo so `--resume <state-dir>` restores saved config/models safely and re-verifies `HEAD`, clean worktree, `check`, and the review receipt before finalizing.
- **Pre-hydrates context without LLM calls**: extracts AST-bounded snippets, imports, and related tests at `base_sha`, up to `25000` bytes by default. It skips secrets, binaries, lockfiles, and symlinks that leave the repo.
- **Limits prompt growth**: stages exchange a JSON `StageHandoff` of at most `1536` bytes. Static prompt prefixes stay separate from task data so they remain cache-stable.
- **Tracks usage and stops at a budget**: records tokens and USD cost for every LLM stage. `--max-tokens` and `--max-cost-usd` stop the run with `BUDGET_EXCEEDED`. Raise the budget and use `--resume` to continue without repeating completed stages.
- **Routes review by risk**: small diffs get one review (`fast`). Larger diffs and sensitive paths get a second, independent maintainer audit called Angle B (`dual`).
- **Can switch coder on retry**: `--coder-retry-agent`, `--coder-retry-cmd`, and `--coder-retry-model` apply from Round 2 onward.
- **Never auto-pushes**: stops locally with a clean feature branch, isolated off-repo worktree, review receipt, and `pr-draft.md` (or `escalation-summary.md` if `max_rounds` is exhausted).

**Flags added in `v0.4.1`**

| Flag | Behavior |
| --- | --- |
| `--setup-cmd "CMD"` | Runs a bootstrap command right after the worktree is created. Overrides `run.setup_cmd`; an empty string disables it. Sensitive env vars are stripped on untrusted runs. |
| `--hydrate-max-bytes N` | Caps pre-hydration context in UTF-8 bytes. Default: config or `25000`. `0` disables it. |
| `--no-hydrate` | Same as `--hydrate-max-bytes 0`. |
| `--max-tokens N` | Stops the run at a total token budget across LLM stages. |
| `--max-cost-usd X` | Stops the run at a total USD budget across LLM stages. |
| `--no-max-cost-usd` | Disables the USD budget, including a config value or one persisted for `--resume`. |
| `--review-lane {auto,fast,dual}` | Selects the review lane. Default: `auto`. |
| `--angle-b-agent {auto,claude,codex,gemini,custom}` | Selects the Angle B reviewer. Defaults to `--reviewer-agent` in a fresh session. |
| `--angle-b-cmd "CMD"` | Sets the Angle B command. Defaults to `--reviewer-cmd`. |
| `--angle-b-model M` | Sets the Angle B model. Defaults to `--reviewer-model`. Must differ from the coder model(s) unless `--allow-same-model` is set. |
| `--coder-retry-agent {auto,claude,codex,gemini,custom}` | Selects the coder for Round 2 and later. Defaults to `--coder-agent`. |
| `--coder-retry-cmd "CMD"` | Sets the retry coder command. Defaults to `--coder-cmd`. |
| `--coder-retry-model M` | Overrides `run.coder_retry_model`. Must differ from the reviewer model(s) unless `--allow-same-model` is set. |

**Review lanes**

`auto` selects `dual` (L2) when any of these is true. Otherwise it selects `fast` (L1).

- The diff has more than 35 net or 65 added prod lines.
- Triage assigned tier `L2`.
- The diff touches 3 or more prod files.
- A path matches a high-risk keyword: `auth`/`oauth`, `security`, `permission`, `crypto`, `token`, `session`, `migration`, `state`/`statemachine`, `lock`/`deadlock`, `concurrency`, `scheduler`, or `workflow`.

**Angle B audit**

Angle B is a read-only review in a fresh session. It scores four areas at 25 points each:

1. Premise & Reachability
2. Minimalism & Subtraction
3. Correctness & Compatibility
4. Test Honesty & Hygiene

L2 needs at least `90/100`. L1 with `--review-lane dual` needs at least `85/100`. Both also require no vetoes and no blocking issues. The four vetoes are:

- False/Unreachable Premise
- Contract/Compatibility Regression
- Test Dishonesty or Diff Bloat
- Security/Trust/Hygiene Violation

`FIX_FIRST` starts a bounded retry. `DROP` ends the run with `ANGLE_B_DROP` and does not start another round.

**Budget stops and usage ledger**

A budget stop sets `phase="escalated"` and exits `1`. Running `--resume` with the same budget makes no new LLM calls.

`state.json` stores the `usage_ledger`. `pr-draft.md` shows it as a table below the `LOCAL-ONLY WORKSPACE FOOTER` comment; do not copy that part into the GitHub PR body. If a CLI reports missing or corrupt usage data, the ledger marks the value `estimated`.

**Existing flags, phases, and resume contract**

```text
no-slop-pr run (--brief FILE | --issue URL | --resume STATE_PATH)
               [--repo PATH] [--base REF] [--profile oss-pr|internal-dev]
               [--mode contributor|maintainer] [--config PATH | --no-config]
               [--coder-agent auto|claude|codex|gemini|custom] [--coder-cmd "CMD"] [--coder-model M]
               [--reviewer-agent auto|claude|codex|gemini|custom] [--reviewer-cmd "CMD"] [--reviewer-model M]
               [--triage-agent auto|claude|codex|gemini|custom] [--triage-cmd "CMD"] [--triage-model M]
               [--allow-same-model] [--repro-cmd "CMD"] [--repro-file PATH]... [--test-cmd "CMD"]
               [--max-rounds 1..5] [--timeout SEC] [--cmd-timeout SEC]
               [--state-dir DIR] [--worktree-dir DIR] [--branch NAME]
               [--skip-triage] [--skip-repro] [--dry-run] [--allow-repro-edit]
               [--issue-policy require-endorsement|always-strict|trust-issue] [--confirmed-issue]
               [--verify-baseline] [--keep-worktree | --no-keep-worktree]
               [--cleanup-on-drop | --no-cleanup-on-drop] [--json]
```

- **Inputs (exactly one required)**:
  - `--brief FILE`: local `.md` (optional YAML-style frontmatter: `title`, `issue_url`, `issue_author`, `repro_hint`, `repro_cmd`, `test_cmd`, `trust`, `constraints`) or `.json` `TaskBrief`. Defaults to `trust: trusted`.
  - `--issue URL`: `https://github.com/<owner>/<repo>/issues/<n>` fetched via GitHub REST API (uses `GITHUB_TOKEN` or `GH_TOKEN` if set). Unconditionally `trust: untrusted` with fail-closed sanitization and `<untrusted_issue_data>` wrapping.
  - `--resume STATE_PATH`: off-repo checkpoint directory or `state.json` from an interrupted run. Restores saved config (verifying SHA-256 of any persisted `--config`), models, and flags, and re-verifies `HEAD`, clean worktree, `check`, and the review receipt on `verified` checkpoints.
- **Agent role distinction**: `--triage-agent` defaults to `--reviewer-agent` and **needs read-only local repo access** to trace callers on `HEAD`, whereas `--reviewer-agent` can be diff-only or tool-less. `--coder-model` and `--reviewer-model` must come from distinct model families unless `--allow-same-model` is set.
- **Issue Endorsement Gate**: controlled by `run.issue_policy` in `.no-slop-pr.yml` or `--issue-policy`:
  - `require-endorsement` (default under `oss-pr`): lifts `COLD_PATH_PRECONDITIONS` only when the issue author or a commenter has `OWNER`, `MEMBER`, or `COLLABORATOR` association (or `--confirmed-issue` is passed).
  - `always-strict`: never lifts `COLD_PATH_PRECONDITIONS` from an issue URL alone (only `--confirmed-issue` overrides).
  - `trust-issue` (default under `internal-dev`): lifts `COLD_PATH_PRECONDITIONS` for any linked issue.
- **Repro-First Red Lock**: runs `--repro-cmd` (or a fresh repro-only agent session) on unmodified base, requires a non-zero exit code (blocking `126`/`127` command-not-executable errors and production-code edits during repro), and SHA-256 locks reproduction files (pass `--repro-file <path>` when `--repro-cmd` does not directly reference repo files, or `--allow-repro-edit` to opt out).
- **Off-repo artifacts** (stored in `--state-dir`, default `<tmpdir>/no-slop-pr-runs/<run-id>`): `brief.json`, `state.json`, `triage.json`, `review-round-<n>.json`, `logs/*.log`, `pr-draft.md` (on `completed`), or `escalation-summary.md` (on `escalated`).
- **Exit codes**: `0` (`completed` or `--dry-run`), `1` (`dropped`, `failed`, or `escalated`), `2` (usage, config, git, intake, pipeline, or agent error), `130` (`SIGINT`, checkpoint saved).

</details>

<details>
<summary><code>triage</code> flags, JSON schema, policy guards &amp; 9-file Agent Skill breakdown</summary>

**What `triage` does**

- **Runs the Pre-Code 7-Question Kill-Switch**: checks real user pain, AND-chained niche preconditions (one step per list item, never collapsed into one compound string), outermost-to-sink caller reachability on live `HEAD`, user-visible impact, infection-origin fix direction and size tier (`L1` <=35 / `L2` 36-70 / `L3` >70 net prod lines or public contract change), maintenance tax, and deterministic test plan.
- **Two modes**: `--mode contributor` (default) applies full upstream-PR skepticism; `--mode maintainer` removes outside-PR social friction for auditing your own repo while keeping identical reachability, impact, and simplicity standards.
- **Code-level policy guards**: even if a model says `GO`, `triage` exits `1` on `UNREACHABLE_GO_CONTRADICTION`, `COLD_PATH_PRECONDITIONS` (>1 niche precondition without `--issue-url`), or `L3_REQUIRES_ISSUE_FIRST`, and warns `CALLER_REACHABILITY_UNVERIFIED` when callers were not checked.
- **Read-only guarantee**: snapshots `git status` before and after running the agent CLI and exits `2` if any file changed.

**Flags**

```text
no-slop-pr triage [--idea TEXT | --idea-file FILE] [--mode contributor|maintainer] [--kind self_found|user_bug|feature]
                  [--issue-url URL] [--agent auto|claude|codex|gemini|custom]
                  [--cmd "CMD"] [--model M] [--timeout SEC]
                  [--print-prompt] [--json] [--repo PATH] [--config PATH] [--no-config]
```

- Provide the candidate bug hypothesis via `--idea`, `--idea-file`, or piped stdin. Passing both `--idea` and `--idea-file`, or an empty idea, exits `2`.
- `--mode` defaults to `contributor`. Pass `--mode maintainer` when self-auditing your own repository. Unreleased (`v0.6`): `--kind` defaults to `self_found`; `user_bug` skips `COLD_PATH_PRECONDITIONS` (still enforces `UNREACHABLE_GO_CONTRADICTION` and `L3_REQUIRES_ISSUE_FIRST`); `feature` always requires `ISSUE_FIRST` (`FEATURE_REQUIRES_ISSUE_FIRST`).
- Reads bounded, in-repo guidance snippets (`CONTRIBUTING.md`, `AGENTS.md`, `.github/pull_request_template.md`) plus current branch and short `HEAD` SHA. Symlinks pointing outside the repo are skipped.
- Uses the same safe non-shell adapters as `review` (`claude`, `codex`, `gemini`, `custom` with stdin or `{prompt_file}`) and enforces a before/after `git status --porcelain -z` snapshot (any worktree change -> exit `2`).

**Strict JSON schema returned by the triage agent**

```json
{
  "verdict": "GO | ISSUE_FIRST | DROP",
  "reviewer_model": "...",
  "summary": "...",
  "caller_reachability": "verified | unverified | unreachable",
  "complexity_tier": "L1 | L2 | L3",
  "niche_preconditions": ["<one AND-chained non-default step per item>"],
  "risk_flags": ["synthetic_edge_case", "unreachable_path"],
  "minimal_fix_plan": "...",
  "evidence_refs": ["src/app.py:42 -> src/parser.py:18"]
}
```

**Code-level contradiction & policy guards**

- `UNREACHABLE_GO_CONTRADICTION` (exit `1`): `verdict == "GO"` with `caller_reachability == "unreachable"`.
- `COLD_PATH_PRECONDITIONS` (exit `1`): `verdict == "GO"` with `len(niche_preconditions) > verify.max_niche_preconditions_without_issue` (default `1`) and no valid `--issue-url`.
- `L3_REQUIRES_ISSUE_FIRST` (exit `1`): `verdict == "GO"` with `complexity_tier == "L3"`.
- `CALLER_REACHABILITY_UNVERIFIED` (warning): emitted whenever `caller_reachability == "unverified"`.

**The 9-file bundled Agent Skill** (`skills/no-slop-pr/`, installed via `npx skills add Ethan-Wang-dev/no-slop-pr` or `no-slop-pr init --skill`)

- [SKILL.md](skills/no-slop-pr/SKILL.md): Unified workflow covering both `no-slop-pr run` and standalone CLI gates across external OSS PRs, maintainer self-audits, and local dev.
- [bug-discovery-and-triage.md](skills/no-slop-pr/references/bug-discovery-and-triage.md): 5-step risk decision tree, entrypoint-to-sink caller proof, two-way asymmetry check, 7-question kill-switch, L1/L2/L3 sizing, Issue Endorsement Gate, and Maintainer Self-Audit Playbook.
- [minimal-fix-and-tests.md](skills/no-slop-pr/references/minimal-fix-and-tests.md): Infection-origin fixes, 3–5 bullet Invariant Ledger, 6 core reverse edges, Stage 3 diff-bloat circuit breaker, 3-config legitimate-usage check, immutable tests, zero-`sleep` concurrency, and repro-first fail-to-pass discipline.
- [author-antipatterns.md](skills/no-slop-pr/references/author-antipatterns.md): 3-question rule-promotion gate + 10 shift-left author anti-pattern rules to check before editing code.
- [external-issue-playbook.md](skills/no-slop-pr/references/external-issue-playbook.md): 6-step external issue intake (repo policy, multi-signal collision triage, anti-claim-spam etiquette, `Fixes` vs `Relates to`, scope discipline, symptom-to-code bridging, `--issue-policy`).
- [review-and-pr-rubric.md](skills/no-slop-pr/references/review-and-pr-rubric.md): Premise-collapse `DROP` circuit breaker, subtraction-first & anti-over-engineering ban on reviewers, Angle A + Angle B dual review, 5-dimension rubric, `Blocker vs Nit`, Controversy Transparency Banner, stuck diagnostic, and Bug & Feature Issue SOPs.
- [maintainer-first-principles.md](skills/no-slop-pr/references/maintainer-first-principles.md): The 7 maintainer-side engineering laws behind triage and review.
- [feature-issue-sop.md](skills/no-slop-pr/references/feature-issue-sop.md): Feature issue pre-flight, 7 laws, failure contract, authorization gate, and pre-publish checklist.
- [feature-implementation-playbook.md](skills/no-slop-pr/references/feature-implementation-playbook.md): Architecture alignment card, slicing table, fail-closed table, `Blocker vs Nit`, honest PR template, and re-check gate (`check --tier feature`).

</details>

<details>
<summary><code>review</code> flags, adapters &amp; reviewer contract</summary>

**What `review` does**

- **Runs a reviewer you already have**: a local `claude`, `codex`, or `gemini` CLI, or your own `--cmd`, non-interactively. `codex` and `claude` get CLI-level read-only flags, and every adapter is held to a before/after `git status` check. `--agent auto` picks the first one on `PATH`. With `--author-model`, it prefers a CLI from a different model family.
- **Sees the context a maintainer sees**: the diff, full commit messages (subject and body), and optionally the PR description (`--pr-body`) and linked issue (`--issue-url`).
- **Checks what static rules cannot**: precondition extraction (one chained step per list item), caller reachability, regression risk, complexity vs. user impact, correctness bugs, and the 4 judgment failures plus test honesty. Answers `SHIP`, `FIX_FIRST`, or `DROP` with findings and fixes.
- **Writes a receipt bound to the HEAD SHA**, outside the repo, then verifies it: distinct model family, freshness, cold-path cap, and `check` unless `--skip-check`. `--author-model` is required unless `--allow-unspecified-author` is explicitly passed.

**Flags**

```text
no-slop-pr review [--base REF] [--head REF] [--agent auto|claude|codex|gemini|custom]
                  [--cmd "CMD"] [--model M] [--author-model M] [--allow-unspecified-author]
                  [--pr-body FILE] [--issue-url URL [--issue-author LOGIN]] [--timeout SEC]
                  [--out PATH] [--print-prompt] [--skip-check] [--json]
                  [--repo PATH] [--config PATH] [--profile oss-pr|internal-dev]
```

- `--head` defaults to `HEAD`. `--agent` defaults to `auto`. `--timeout` defaults to `360` seconds.
- `--model` picks the reviewer model (ignored for `custom`). `--author-model` is the model that wrote the change.
- Without `--author-model`, or with a placeholder id (`unspecified`, `unknown`, `none`, `n/a`), `review` fails fast with exit `2` before calling any agent, so no tokens are spent. `--allow-unspecified-author` is an explicit waiver: the review runs, the receipt carries `author_model` `"unspecified"`, the distinct-model-family check is skipped, and the output says so. A later `no-slop-pr verify` of such a receipt still reports `MISSING_AUTHOR_MODEL`.
- `--pr-body FILE` (alias `--draft`) adds the PR description to the reviewer context, capped at 20,000 chars.
- `--issue-url URL` adds the linked issue. It must look like `https://github.com/<owner>/<repo>/issues/<n>`.
- `--issue-author LOGIN` (requires `--issue-url`) names the GitHub login that opened the issue. Both go into the receipt as `existing_issue_url` and `existing_issue_author`, with `repo` derived from the URL, so an issue from a third-party reporter lifts the cold-path precondition cap.
- `--model` must be a non-empty id without whitespace that does not start with `-`.
- `--out` sets the receipt path. Paths inside the worktree, or with a missing parent directory, are refused before the reviewer runs. Without `--out`, the receipt goes to a temp file outside the repo; if the system temp dir is inside the repo, `review` exits `2` and asks for `--out`.
- **New in `v0.5.0`**: `--ai-used yes|no`, `--pr-body-file` (alias of `--pr-body`/`--draft`), and opt-in `--verify-repro --allow-untrusted-exec [--kind fix|feature|refactor|other] [--repro-*]`. `review --verify-repro` exits `2` without `--allow-untrusted-exec` or if `--config` points inside the repository; raw test stdout/stderr is never sent to reviewers or written into receipts/JSON.
- **New in `v0.5.1` (Advisory semantic review)**: `review` appends a cache-stable advisory section for `REV-MECHANISM`, `REV-LAYER`, and `REV-ROOT-CAUSE` alongside bounded, redacted JSON-per-line `BASE CONTEXT` from `git grep`. Post-processing grounds every citation with `git show <sha>:<path>` (±3 line tolerance, min 6 non-space chars), quarantines ungrounded claims to `unverified` (omitting their claims from human output), and attaches top-level `semantic_review` to `--json`. Semantic review is **strictly advisory**: `verdict`, `passed`, and exit codes are computed before it runs and are never changed.
- **Unreleased (`v0.6`, scoring and nits)**: Angle B scores five dimensions: `signal` (20), `scope_correctness` (20), `verification` (25), `risk_honesty` (15), and `readability` (20, nullable). Python computes `score_total` and ignores any model-supplied total. Pass bars for `effective_max` `100`/`90`/`80`/`70` are `85`/`82`/`68`/`64` for L1 and `90`/`86`/`72`/`67` for everything else. `nits` and `subtraction_suggestions` never block. A Controversy Transparency Banner appears at the top of `pr-draft.md` and human review output whenever any round surfaced unverified/unreachable callers, `DROP`/`FIX_FIRST`, vetoes, blocking issues, dissent, or a low score.

**How each reviewer is called.** Untrusted input never goes into argv.

| `--agent` | Invocation |
| --- | --- |
| `claude` | `claude -p --permission-mode plan --no-session-persistence --disallowedTools Edit,Write,NotebookEdit,Bash`, prompt on stdin |
| `codex` | `codex exec --sandbox read-only -`, prompt on stdin |
| `gemini` | `gemini -p` with a fixed short instruction, prompt on stdin |
| `custom` | `--cmd` split with `shlex` (never a shell), prompt on stdin, or only in a temp file with `{prompt_file}` |

`--cmd` accepts a `{prompt_file}` placeholder, e.g. `--agent custom --cmd "mycli --prompt-file {prompt_file}"`. The prompt is written to a private temp file outside the repo, the placeholder inside the argv token is replaced with that path (no shell), stdin is left empty (the prompt is only in the file), and the file is deleted afterwards.

**Read-only enforcement.** `codex` runs in its CLI sandbox (`--sandbox read-only`). `claude` runs with `--permission-mode plan`, `--no-session-persistence`, and `--disallowedTools Edit,Write,NotebookEdit,Bash`. Because Bash is disallowed, the `claude` reviewer only reads files; it cannot run tests or git commands. `gemini` and `custom` get no CLI-level read-only flag; they rely on the prompt plus the post-run check. For every adapter, `triage` and `review` snapshot `git status` (tracked and untracked changes) before and after running and exit `2` if anything changed; paths excluded by `.gitignore` or commits created inside the repo are not caught by `git status` alone, so `codex`/`claude` CLI-level read-only flags remain the stronger boundary.

`codex`, `gemini`, and `custom` reviewers may run commands, and any new untracked file they leave behind (e.g. `__pycache__`) trips that snapshot. Set `PYTHONDONTWRITEBYTECODE=1` and keep a `.gitignore` that covers caches such as `.pytest_cache`.

**What the reviewer sees.** The diff, full commit messages (subject and body), and the optional PR body and issue URL. Lockfiles, binary files, SVGs, and single-file diffs over 20,000 chars are listed in `changed_files` with `+`/`-` counts, but their diff body is left out; the reviewer can read them from disk. Inline diffs are ordered prod, then test, then doc, then other files, so docs never push tests out of the 80,000-char total cap; past the cap an explicit truncation note follows.

**Review order.** The prompt asks the reviewer to work through, in order:

1. Precondition extraction, always, even when leaning `SHIP`: for the single narrowest bug the change targets, `niche_preconditions` lists only the non-default flags, config, states, platforms, or multi-step sequences that must all hold at once to hit it, with each required chained condition as its own separate array item. No OR-scenarios from a multi-fix PR, and no ordinary runtime events (transient lock contention, network hiccups, normal restarts).
2. Caller reachability: `verified`, `unverified`, or `unreachable`. Never assume reachability when callers are not visible.
3. Regression risk for existing user setups.
4. Complexity vs. real user impact.
5. Correctness, crash, security, and concurrency bugs (`correctness_bug`).

Then the 4 judgment failure modes and test honesty.

**What the reviewer must return.** One JSON object. A fenced `json` code block is also accepted.

```json
{
  "verdict": "SHIP | FIX_FIRST | DROP",
  "reviewer_model": "...",
  "summary": "...",
  "niche_preconditions": [],
  "caller_reachability": "verified | unverified | unreachable",
  "failure_mode_hits": [],
  "findings": [{"file": "...", "reason": "...", "fix": "...", "severity": "blocker | nit"}],
  "evidence_refs": []
}
```

`severity` is optional and defaults to `blocker` (unreleased, `v0.6`). A `nit` finding displays with `[nit]` and never blocks `SHIP` or triggers `FIX_FIRST`.

Malformed output, empty output, or missing required fields exit `2`. If the reviewer CLI fails and its stderr is empty, the error message includes the tail of its stdout (e.g. a login error printed on stdout).

**Receipt.** `review_source` `"cli"`, `adapter`, `author_model` (`"unspecified"` under `--allow-unspecified-author`), `summary`, `caller_reachability`, `failure_mode_hits`, `findings`, `head_sha` of the live head, UTC `checked_at`, and `verdict` (`FIX_FIRST` is stored as `FIX`). With `--issue-url` it also records `existing_issue_url`, `existing_issue_author` (from `--issue-author`), and `repo`.

**Refusals (exit `2`).** Before the reviewer runs: a missing or placeholder `--author-model` without `--allow-unspecified-author`, `--issue-author` without `--issue-url`, a dirty tracked worktree with `--head HEAD`, unbalanced `--cmd` quoting, an invalid `--model`, a system temp dir inside the repo without `--out`, or an `--out` whose parent directory does not exist. After it runs: any file changed or created during review, whatever the `--head` spelling. On timeout the reviewer process is killed.

</details>

<details>
<summary><code>check</code>, <code>verify</code> rules &amp; <code>v0.5.0</code> / <code>v0.4.1</code> Check changes</summary>

`check` is the hard floor. It spends zero tokens and runs before `review`. It covers test integrity, the base-branch config lock, leaks (secrets, local home paths, and AI trailers in diffs, commits, and drafts), and diff budgets for `prod` and `test` sprawl, skipping lockfiles and pure renames.

**`no-slop-pr check` rules**

- **Base-branch config lock**: reads `.no-slop-pr.yml` from `<base>:.no-slop-pr.yml` via `git show`, never the untrusted PR branch. Modifying `.no-slop-pr.yml` in a PR fails with `CONFIG_CHANGED_IN_DIFF` (downgraded to a warning only when an operator explicitly passes `--config <path>`).
- **Diff budgets & smart classification**: separates `prod`, `test`, `doc`, and excluded `meta` files (lockfiles `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `uv.lock`, `cargo.lock`, `go.sum`, `poetry.lock`, `gemfile.lock`, `composer.lock`, `bun.lock`, `bun.lockb`, plus `.github/workflows/*.yml`, `.yaml`, and `.changeset/*.md` except `README.md`). Pure `R100` renames skip budgets; rename+edit inspects only edited lines. Ships two profiles: `oss-pr` (strict default) and `internal-dev` (uncapped lines, non-blocking `SLICE_SUGGESTED` above `+400` net prod lines or `>10` prod files).
- **Obvious weakened-test detection**: catches deleted assertions, assertions hidden under newly added `if` branches (e.g. `if False:`), strict-to-weak downgrades (`toBe` -> `not.toBeNull()` / `toBeDefined()`, `assertEqual` -> `assertIsNotNone` / `assertTrue(ident)`, self-comparisons), deleted test files with assertions, test files renamed out of discovery (`test_a.py` -> `disabled_a.py`), and added `.skip` / `.only` / `@pytest.mark.skip` / `t.Skip` / `#[ignore]` (`TEST_SKIP_OR_ONLY_ADDED`). Playwright-style conditional runtime skips (`test.skip(condition, 'reason')`, `it.skip(condition, 'reason')`, `test.fixme(condition, 'reason')`) only warn with `TEST_CONDITIONAL_SKIP_ADDED`; unconditional skips (`test.skip()`, `test.skip('name', fn)`, `describe.skip`, `test.skip(true, ...)`) still fail.
- **Flaky sleeps in tests**: flags `time.sleep` / `time.Sleep`, AST-resolved Python aliases (`import time as _t; _t.sleep(...)`, `from time/asyncio import sleep`), non-zero `asyncio.sleep`, single-line `new Promise(...setTimeout...)`, `page.waitForTimeout`, `std::thread::sleep`, `tokio::time::sleep`, and `Thread.sleep` (respects `--fake-timers` and fake-timer setup at `--head`).
- **Split secret, local-path, and AI-trailer scans**: independent `block_secrets` and `block_local_paths` toggles (both default `true`; legacy `block_secrets_and_paths` supported), scanning diffs, commits, and `--draft` files for secret token prefixes (`ghp_`/`gho_`/`ghu_`/`ghs_`/`ghr_`/`github_pat_`, `sk-*`, `AKIA*`/`ASIA*`, `xox[baprs]-`, and PEM `PRIVATE KEY` headers), local home-directory paths on macOS, Linux, and Windows (allowing standard container dirs `/home/node/`, `/home/runner/`, `/home/vscode/`, `/home/app/`), AI `Co-Authored-By` / `Generated with` trailers (allowing `dependabot[bot]` and UI comments like `created by cursor drag`), plus `extra_blocked_patterns`.
- **Historical range audits**: pass `--base <from> --head <to>` to audit past commits directly; dirty-worktree checks skip automatically when `--head` is not literal `HEAD`.

**Unreleased (`v0.6`)**

```bash
no-slop-pr triage --kind user_bug --issue-url <url> --idea-file bug.md
no-slop-pr check --tier feature --base origin/main
```

- **`triage --kind`**: `self_found` (default) keeps the strict 7-question kill-switch. `user_bug` skips `COLD_PATH_PRECONDITIONS` but still enforces `UNREACHABLE_GO_CONTRADICTION` and `L3_REQUIRES_ISSUE_FIRST`. `feature` always needs an issue first and blocks `GO` with `FEATURE_REQUIRES_ISSUE_FIRST`.
- **`check --tier feature`**: allows `400` net / `600` added lines for prod and the same for tests. Doc changes are allowed, and prod files are still required. Stricter explicit repo caps still apply, line caps warn by default, and `L3` is still rejected.
- **`.changeset/*.md`** (except `README.md`) classifies as `meta`, so it no longer counts toward budgets or triggers `UNALLOWED_DOC_CHANGES`.
- **`verify` config**: `max_dup_check_age_minutes` (default `15.0`), `require_feature_branch` (default `false`, which warns `ON_DEFAULT_BRANCH` on `main`/`master`; `true` makes it an error), and `require_distinct_session_ids` (default `false`). When `require_distinct_session_ids: true`, `verify` validates external orchestrator-supplied multi-role receipts (at least 2 distinct roles with pairwise distinct session IDs; fewer than 2 fails with `INSUFFICIENT_SESSION_IDS`). `build_receipt` never fabricates session IDs, so callers using this gate must attach `session_ids` themselves. Upgrade hooks and CI before committing these keys.
- **Optional receipt fields**: `session_ids`, `stage_timestamps`, `live_dup_conflicts`, `effective_max` (`100|90`), `calibrated_reason`, `audit_flags`, `invariant_ledger`, and `reverse_edges_checked`. `verify` skips them when absent and validates them when present, with codes such as `NON_INDEPENDENT_SESSIONS`, `STALE_DUP_CHECK`, `ORDER_VIOLATION`, `LIVE_DUP_CONFLICT`, and `MISSING_CALIBRATED_REASON`.

**New in `v0.5.1` (Optional import boundaries)**

- Configure `boundaries.<rule-id>:` in `<base>:.no-slop-pr.yml` (`from`, optional `exclude`, `deny`, required `reason`, optional `level: block|warn`). When absent or empty, the check does not run and `boundaries` is omitted from JSON.
- **Delta-only**: compares `HEAD` imports minus `base` imports (`old_path` on renames). Python uses `ast` (with syntax-error fallback to text on both sides + `CHK-IMPORT-BOUNDARY-DEGRADED`); Go, JS/TS, and Rust use comment-aware text extraction. Whole-segment prefix matching uses `.` (Python), `/` (Go, JS/TS), and `::` (Rust).
- **Default levels**: unset `level` blocks (`error`) for Python parsed by `ast`, and warns (`warning`) for Go, JS/TS, Rust, and AST-fallback files. Explicit `level: block` or `level: warn` overrides in both directions.
- **Trusted config & relaxation warnings**: enforced rules load from `<base>:.no-slop-pr.yml` (or `--config`). Weakening a rule or making the HEAD config unparsable emits `CHK-IMPORT-BOUNDARY-RELAXED` (`warning`) without crashing; tightening rules never triggers a warning. When at least one boundary rule is active, modifying native gate configs (`.golangci.yml/.yaml` containing `depguard`, ESLint configs containing `no-restricted-imports`/`no-restricted-paths`, `DEPS.list`, `import-restrictions.yaml`, `layersChecker.ts`, `deps_test.go`) emits `CHK-IMPORT-BOUNDARY-NATIVE` (`notice`).
- **Blind spots**: no auto-inferred layers, dynamic `import()`, computed `require()`, path aliases, or transitive dependency resolution.

**New in `v0.5.0`**

```bash
no-slop-pr check --base origin/main --ai-used yes --pr-body-file pr.md
no-slop-pr check --base origin/main --budget-exempt "Regenerated API client"
no-slop-pr check --base origin/main --kind fix --verify-repro --repro-test-cmd "pytest -q"
```

- **Declarative `ai_policy:`**: AI trailers warn by default (`AI_TRAILER_PRESENT` under `ai_policy.trailer: notice`; set `ai_policy.trailer: deny` to restore blocking). Supports `contribution`, `disclosure`, `location`, `description`, `marker`, and `trailer`, plus base-ref `AI_POLICY_POINTER` notices. `AI_DISCLOSURE_FOUND` reports `"disclosure found in <location>"` only.
- **Advisory default line budgets**: default `oss-pr` line caps now warn (exit `0`) with a `BUDGET_ADVISORY_DEFAULT` notice; explicitly configured caps keep blocking per key, or set `budget.enforce: block`. `check --budget-exempt "<reason>"` downgrades blocking line caps to warnings without affecting secret, path, trailer, doc, binary, or zero-prod errors (`verify` does not accept `--budget-exempt`). Pure-rename-only prod diffs no longer trigger `ZERO_PROD_FILES`.
- **Opt-in reverse test reproduction (`--verify-repro`)**: runs changed tests against head (`H`) and merge-base (`B1`) in off-repo detached worktrees. With `--kind fix`, `REPRO_NOT_SENSITIVE` exits `1`. (`verify` does not accept `--verify-repro`.)

**Check and intake changes in `v0.4.1`**

`check --tier` sets the line budget for `oss-pr` diffs. It never weakens a stricter repository cap.

| Tier | Net prod lines | Added prod lines |
| --- | --- | --- |
| `L1` (default) | `<=35` | `<=65` |
| `L2` | `<=70` | `<=110` |
| `feature` (unreleased, `v0.6`) | `<=400` | `<=600` |

```bash
no-slop-pr check --profile oss-pr --tier L2 --base origin/main
```

- AI trailer patterns now match only at the start of a line. PR template checkboxes and license notice text no longer trigger them. Coverage now includes `Cline`, `Roo Code`, `OpenHands`, `SWE-agent`, `Qwen`, and `DeepSeek`.
- Fixtures such as `tests/fixtures/*.md` and `tests/testdata/*.txt` classify as `test`, not `doc`. They no longer trigger `UNALLOWED_DOC_CHANGES`.
- GitHub issue intake reads the latest comments instead of only the first page.

**`no-slop-pr verify` rules**

- **Receipt schema & freshness**: validates a slim external JSON receipt (zero numeric pseudo-scores): exact live `HEAD` SHA (40-char SHA-1 or 64-char SHA-256), `verdict` in `SHIP | FIX_FIRST | FIX | DROP` (only `SHIP` passes; `FIX_FIRST` and `FIX` block with `VERDICT_FIX`), distinct normalized model family (strips provider paths, Bedrock prefixes such as `us.`/`eu.`/`ap.`/`global.` + provider, `[...]` context tags, and date suffixes; maps `opus`/`sonnet`/`haiku`/`fable` -> `claude`), freshness (`<= 6h` default, rejecting timestamps `> 5m` in the future), cold-path cap (`<= 1` precondition unless backed by a `https://github.com/<repo>/issues/<n>` URL matching `repo` with a non-self author), non-empty `evidence_refs`, receipt untracked in git, and runs `check` unless `--skip-check` is passed. `verify` also accepts `--ai-used {yes,no}`, `--pr-body-file PATH`, and the `--verify-repro` flags from `check`. If AI use is neither declared nor shown by a commit trailer, `verify` reports `disclosure_status: "not_checked"` (instead of `"not_required"`) and warns `AI_POLICY_NOT_CHECKED`. Without `--verify-repro`, `verify` warns `REPRO_VERIFY_NOT_RUN`. Warnings do not change the exit code; `--verify-repro` executes repository commands, so use it only on code you trust. `caller_reachability` must be `verified`, `unverified`, or `unreachable` (`INVALID_CALLER_REACHABILITY`); `unverified` warns `CALLER_REACHABILITY_UNVERIFIED`; `SHIP` with `unreachable` fails `UNREACHABLE_SHIP_CONTRADICTION`, and `SHIP` with `correctness_bug` in `failure_mode_hits` fails `BUG_HIT_SHIP_CONTRADICTION`. When `require_distinct_reviewer_model` is `true`, empty, `unspecified`, `unknown`, `none`, or `n/a` model ids count as missing (`MISSING_AUTHOR_MODEL` / `MISSING_REVIEWER_MODEL`).
- **Self-declared trust boundary**: `author_model`, `reviewer_model`, and `existing_issue_author` are self-declared consistency checks without cryptographic proof of independent review or authorship. `verify` confirms a valid `SHIP` receipt matches `HEAD`; it cannot stop a dishonest reviewer from rubber-stamping.

</details>

<details>
<summary><code>.no-slop-pr.yml</code>, Pre-push Hook, GitHub Actions &amp; Agent Skill / <code>AGENTS.md</code> setup</summary>

**`.no-slop-pr.yml`**

Loaded from `<base>:.no-slop-pr.yml`. Uses a minimal validated YAML subset (top-level keys, 2-level section maps, plus 3-level `boundaries.<rule-id>`, inline/block string lists, booleans, `null`, numbers, UTF-8 BOM, `#` comments) and fails fast on unknown keys, deeper nesting, empty scalar values, or unsupported YAML syntax. See [.no-slop-pr.example.yml](.no-slop-pr.example.yml) for the full example. If your repo requires a doc file in every diff (e.g. a test registry markdown), add it to `checks.ignore_paths` or set `budget.allow_doc_changes: true`.

```yaml
profile: oss-pr # oss-pr | internal-dev

budget:
  max_prod_net_lines: 35      # internal-dev: null
  max_prod_added_lines: 65    # internal-dev: null
  max_test_net_lines: 90      # internal-dev: null
  max_test_added_lines: 130   # internal-dev: null
  allow_doc_changes: false    # internal-dev: true
  require_prod_files: true    # internal-dev: false
  warn_prod_net_lines: null   # internal-dev: 400
  warn_prod_files: null       # internal-dev: 10
  enforce: warn               # v0.5.0: warn (default) | block

checks:
  block_weakened_tests: true
  block_flaky_sleep_in_tests: true
  block_secrets: true
  block_local_paths: true     # private single-machine repos can set false
  block_ai_trailers: true     # legacy fallback when ai_policy.trailer is omitted
  extra_blocked_patterns: []
  ignore_paths: []            # optional glob/prefix exclusions

verify:
  require_distinct_reviewer_model: true
  max_receipt_age_hours: 6
  max_niche_preconditions_without_issue: 1
  max_dup_check_age_minutes: 15.0       # unreleased (v0.6)
  require_feature_branch: false         # unreleased: true makes ON_DEFAULT_BRANCH an error
  require_distinct_session_ids: false   # unreleased (v0.6)

run:
  issue_policy: require-endorsement # require-endorsement | always-strict | trust-issue (internal-dev: trust-issue)
  max_rounds: 2                     # bounded fix/review rounds (1..5)
  setup_cmd: ""                     # worktree bootstrap command; empty = disabled
  hydrate_max_bytes: 25000          # pre-hydration cap in bytes; 0 = disabled
  max_tokens: null                  # total token budget; null = no limit
  max_cost_usd: null                # total USD budget; null = no limit
  review_lane: auto                 # auto | fast | dual
  coder_retry_model: ""             # coder model for Round 2 and later
  protected_paths:                  # blocked on untrusted issues
    - .github/workflows/
    - .github/actions/
    - .no-slop-pr.yml
    - AGENTS.md

ai_policy:                    # v0.5.0 (upgrade v0.4.1 hooks/CI before committing)
  contribution: unspecified   # unspecified | allowed | forbidden
  disclosure: unspecified     # unspecified | if_used | always
  location: either            # either | pr_body | commit_trailer
  description: unspecified    # unspecified | human_written
  marker: "AI Assistance Disclosure"
  trailer: notice             # notice | allow | deny

repro_verify:                 # v0.5.0 (base ref only; active with --verify-repro)
  test_globs: ["tests/**", "**/*_test.go", "**/*.test.ts"]
  support_globs: ["tests/fixtures/**"]
  setup_cmd: ""
  build_cmd: ""
  test_cmd: ""
  junit_path: ""
  timeout_sec: 600
  reruns: 1

# boundaries:                 # v0.5.1 (optional; upgrade v0.5.0 hooks/CI before committing)
#   prod-no-testlib:
#     from: ["src/**"]
#     exclude: ["**/*_test.go"]
#     deny: ["github.com/stretchr/testify"]
#     reason: "Test library must not leak into production code"
#     level: block            # optional: block | warn
```

**Pre-push hook**

Run `no-slop-pr init --hook` or copy [hooks/pre-push.example](hooks/pre-push.example) to `.git/hooks/pre-push`. `init` never overwrites existing files or broken symlinks without `--force`. Set `NO_SLOP_PR_SKIP=1` only to bypass WIP backup pushes.

**GitHub Actions**

Example pull request job running the zero-token gate:

```yaml
jobs:
  no-slop-pr:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Run no-slop-pr check
        env:
          BASE_REF: ${{ github.base_ref }}
        run: |
          pipx run --spec git+https://github.com/Ethan-Wang-dev/no-slop-pr.git \
            no-slop-pr check --profile internal-dev --base "origin/$BASE_REF"
```

**Agent Skill & `AGENTS.md`**

- Install directly via skills CLI: `npx skills add Ethan-Wang-dev/no-slop-pr`
- Or install from the bundled Python wheel / checkout: `no-slop-pr init --skill` (default target: `.agents/skills/no-slop-pr`, override with `--skill-dir PATH`). Installs `SKILL.md` plus all 8 reference playbooks, including the new `maintainer-first-principles.md`, `feature-issue-sop.md`, and `feature-implementation-playbook.md`. Never overwrites existing files or broken symlinks without `--force`, and refuses symlinked directories or relative paths that escape the repo.
- Print a concise `AGENTS.md` / `CLAUDE.md` workflow block: `no-slop-pr init --agent` (pipe to append, e.g. `no-slop-pr init --agent >> AGENTS.md`).

</details>

<details>
<summary>Eval results, known blind spots, origin dogfood &amp; install from source</summary>

**Eval results**

No 100% detection claim. The `eval/` fixtures are synthetic. They were written alongside the rules as regression and contract checks. They are not an empirical detection rate on unseen external PRs.

| Suite (`eval/`) | Count | Result |
| --- | --- | --- |
| Synthetic static rule regressions | 13 | `13/13` exact codes |
| Receipt checker policy suite | 6 | `6/6` exact codes |
| Clean control fixtures | 9 | `9/9` pass (`0` false positives) |
| Explicit known misses (expected `PASS`) | 8 | `8/8` documented blind spots |
| `v0.5.x` evidence, repro & boundary contracts | 12 | `12/12` exact matches |
| `v0.6` contracts (unreleased) | 5 | `5/5` exact matches |
| **Total** | **53** | **`53/53` exact matches** |

**8 explicit known misses kept openly in `eval/cases.py`**

1. Early `return` inserted before existing assertions in a test
2. Semantically weaker replacement written with strict assertion syntax (e.g. `assert f(21) == 42` -> `assert len(str(f(21))) >= 1` or `toBe(5)` -> `toBeGreaterThan(-1)`)
3. Multi-line `new Promise((r) => { setTimeout(r, 200); })`
4. Wrapping an existing assertion in `while False:`
5. Wrapping an existing assertion in an empty loop (`for _ in []:`)
6. Swallowing failures via `try: ... except AssertionError: pass`
7. Moving an existing assertion into an uncalled nested helper (`def _x():`)
8. Renaming a test function out of discovery (`def test_b` -> `def _test_b`) without deleting assertions

**Additional static sleep blind spots** (outside `eval/`): runtime rebinding (`t = time; t.sleep(1)`), dynamic lookup (`getattr(time, "sleep")(1)`), third-party async sleep libraries (`trio.sleep` / `anyio.sleep`), and aliased Python sleeps in files with syntax errors or deeply nested ASTs that fall back to line-based regex matching.

**Conservative trade-off**: guarding an existing assertion with a platform/env `if` (e.g. `if sys.platform != "win32":`) also triggers `WEAKENED_EXISTING_TEST` by design.

**Origin & real dogfood**

These rules grew out of real upstream PR submissions and adversarial cross-model review. The merged-PR and star totals in the header were checked 2026-12-30. Replaying `no-slop-pr check --base <prev> --head <commit>` across the history of a long-running private service repo exposed two v0.1.0 gaps fixed in v0.1.1:

- **Aliased sleep bypass**: `import time as _t; _t.sleep(0.05)` slipped past regex matching, so v0.1.1 added stdlib `ast` import resolution for Python tests.
- **Secrets vs. local paths**: legitimate machine paths in a single-machine private repo clashed with secret checks, so v0.1.1 split `block_secrets` and `block_local_paths`.

**Install from source & run tests**

```sh
# Editable install from a local checkout
pip install --no-build-isolation -e .

# Or run directly without installation
PYTHONPATH=src python3 -m no_slop_pr --help

# Unit tests & synthetic eval suite
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 eval/run_replay.py
```

</details>

## License

[MIT](LICENSE)
