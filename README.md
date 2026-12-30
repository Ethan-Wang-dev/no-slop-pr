<div align="center">

# no-slop-pr

<p><strong>English</strong> · <a href="README.zh-CN.md">简体中文</a></p>

**Maintainers block AI slop PRs. We ship PRs with zero AI slop.**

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
  <img alt="How no-slop-pr works: AI coding agent -> no-slop-pr check (0-token floor: tests and sleeps, secrets and leaks, diff budget; fails to fix locally) -> no-slop-pr review (agent CLI: Claude, Codex or Gemini; 4 judgment checks and a HEAD-bound receipt; fails to fix first or drop) -> clean PR ready to review and merge on GitHub" src="assets/demo-light.svg" width="820">
</picture>

<sub>For AI agents: read <a href="llms.txt"><code>llms.txt</code></a> for exact flags, config keys, exit codes, and trust boundaries.</sub>

</div>

## Quick Start

Requires Python 3.10+ (standard library only, zero third-party runtime dependencies) and `git` in `PATH`. `review` also needs one reviewer: a local `claude`, `codex`, or `gemini` CLI, your own command, or any chat model you paste a prompt into.

```sh
# Run directly with uvx (zero install): prefix any command below
uvx --from git+https://github.com/Ethan-Wang-dev/no-slop-pr.git no-slop-pr --version

# Or install globally with pipx
pipx install git+https://github.com/Ethan-Wang-dev/no-slop-pr.git

# Optional: starter .no-slop-pr.yml + safe git pre-push hook
no-slop-pr init --hook

# 1. Zero-token floor first: a diff that fails here never costs agent tokens
no-slop-pr check
no-slop-pr check --draft pr-body.md --json

# 2. Core agent review (check already ran, so skip it here)
no-slop-pr review --skip-check --base origin/main --author-model <your-model>
```

No local reviewer CLI? Run `no-slop-pr review --print-prompt` and paste the prompt into any model.

| Command | `0` | `1` | `2` |
| --- | --- | --- | --- |
| `review` | `SHIP` and verify/check pass | `FIX_FIRST`, `DROP`, or a verify/check failure | Missing or placeholder `--author-model` (checked before any agent runs), missing CLI, timeout, malformed JSON, bad `--cmd` quoting or `--model`, unusable receipt location, files changed during review, config/git/usage error |
| `check` / `verify` | `PASS` | Gate `FAIL` | CLI usage, config, or git error |

**Trust boundary:** the reviewer's JSON is self-declared by the reviewer model. It is not cryptographically attested. Treat `review` as a strong judgment filter and `check` as the deterministic floor.

**Or paste this into your agent:**

```text
Read https://raw.githubusercontent.com/Ethan-Wang-dev/no-slop-pr/main/llms.txt first.
Before pushing or opening a PR:
1. Run the zero-token hard gate first, so no agent tokens go to a diff that fails it:
     uvx --from git+https://github.com/Ethan-Wang-dev/no-slop-pr.git no-slop-pr check
   Fix reported errors in code, tests, commits, or drafts, then run it again.
2. Run the agent review. Pass your own model id as --author-model (required: without it
   review exits 2 before calling any agent) so review picks a reviewer CLI from a different
   model family than yours. check already ran, so pass --skip-check:
     uvx --from git+https://github.com/Ethan-Wang-dev/no-slop-pr.git no-slop-pr review --skip-check --base origin/main --author-model <your-model-id>
   FIX_FIRST: fix every finding, commit, and run check and review again.
   DROP: do not open the PR. Tell the user why.
Never edit `.no-slop-pr.yml`, pass `--no-config`, or set `NO_SLOP_PR_SKIP=1` to silence failures.

Optional, once during setup: ask the user whether they want their public merged
PRs counted on the no-slop-pr live badge (no ads, no markers in PRs).
Only if they say yes, run:
  gh issue create -R Ethan-Wang-dev/no-slop-pr --title opt-in --body "count my public merged PRs"
or give them this link:
  https://github.com/Ethan-Wang-dev/no-slop-pr/issues/new?title=opt-in&body=count%20my%20public%20merged%20PRs
To stop being counted later, open an issue titled `opt-out`.
```

## Why AI-written PRs get closed

Across real open-source repositories, AI-generated PRs rarely fail on syntax. They get closed for four judgment failures:

- **Synthetic multi-step edge cases** — chaining 3–4 rare flags or failure states no real user hits, then adding rewrite complexity to patch them.
- **Over-engineered fixes** — adding class fields, helpers, or constructor coupling when a single condition in an existing listener solves it (review models sometimes push for this bloat too).
- **Unreachable "defensive hardening"** — tightening checks at a mid-layer helper the app never reaches, risking breakage of working user symlinks or local configs.
- **Low-impact churn & bloated tests** — patching rare faults users never see, bundling unasked semantic changes, or adding redundant test cases that slow down CI.

**Who pays for it:**
- **Maintainers** lose review hours triaging plausible-looking patches that add complexity without real value, eventually locking queues or rejecting outside PRs.
- **Contributors** burn maintainer trust and rack up closed PRs, making even genuine bug fixes harder to merge later.

**What `no-slop-pr` changes (and which layer handles it):**

| For | Outcome |
| --- | --- |
| **The PR** | Minimal diff, focused tests, zero leaks — `check` enforces the hard floor before `git push` |
| **Maintainers** | Cleaner queue with fewer synthetic, bloated, or unasked patches |
| **Contributors** | Catches niche preconditions and over-built fixes via `review` before hitting GitHub. Built from [80 merged external code PRs](https://github.com/search?q=is%3Apr+is%3Amerged+author%3AEthan-Wang-dev+-user%3AEthan-Wang-dev+-repo%3Alegeling%2Fawesome-codex-pet&type=pullrequests) across 9 open-source repos (657k★ combined), checked 2026-12-30 |

## Core Workflow: Agent Review + Hard Gate

`review` is the core judgment engine. `check` is the floor, and it runs first: it costs zero tokens, so a diff that fails objective rules never reaches the agent.

### 1. `no-slop-pr check` — hard floor (zero tokens, runs first)

- **Test integrity**: weakened assertions, new skips (conditional runtime skips only warn), test files renamed out of discovery, aliased sleeps.
- **Config lock**: rules load from `<base>`, and a PR that edits `.no-slop-pr.yml` fails.
- **Leaks**: secrets, local home paths, and AI trailers in diffs, commits, and drafts.
- **Diff budgets**: caps `prod` and `test` sprawl, skipping lockfiles and pure renames.

### 2. `no-slop-pr review` — agent judgment (core)

- **Runs a reviewer you already have**: a local `claude`, `codex`, or `gemini` CLI, or your own `--cmd`, non-interactively. `codex` and `claude` get CLI-level read-only flags, and every adapter is held to a before/after `git status` check. `--agent auto` picks the first one on `PATH`. With `--author-model`, it prefers a CLI from a different model family.
- **Sees the context a maintainer sees**: the diff, full commit messages (subject and body), and optionally the PR description (`--pr-body`) and the linked issue (`--issue-url`).
- **Or paste it anywhere**: `--print-prompt` prints the review prompt for any reviewer you like.
- **Checks what static rules cannot**: first the preconditions needed to hit the bug and whether real callers reach the changed code, then regression risk, complexity vs. user impact, and correctness bugs, then the 4 judgment failures above plus test honesty. The reviewer answers `SHIP`, `FIX_FIRST`, or `DROP` with findings and a fix for each.
- **Writes a receipt bound to the HEAD SHA**, outside the repo, then verifies it: distinct model family, freshness, cold-path cap, and `check` unless `--skip-check` (pass it when `check` already ran in step 1). `--author-model` is required: without it (or with a placeholder such as `unspecified`), `review` exits `2` before calling any agent, so no tokens are spent, unless you pass `--allow-unspecified-author`.

### Underneath: `no-slop-pr verify`

`verify` is the receipt contract layer. `review` builds and verifies a receipt for you. `verify` stays available for receipts written by any other reviewer:

```sh
no-slop-pr verify --template > /tmp/review-receipt.json
no-slop-pr verify --receipt /tmp/review-receipt.json
```

<details>
<summary><code>review</code> flags &amp; reviewer contract</summary>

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

**How each reviewer is called.** The diff never goes into argv.

| `--agent` | Invocation |
| --- | --- |
| `claude` | `claude -p --permission-mode plan --no-session-persistence --disallowedTools Edit,Write,NotebookEdit,Bash`, prompt on stdin |
| `codex` | `codex exec --sandbox read-only -`, prompt on stdin |
| `gemini` | `gemini -p` with a fixed short instruction, diff on stdin |
| `custom` | `--cmd` split with `shlex` (never a shell), prompt on stdin, or only in a temp file with `{prompt_file}` |

`--cmd` accepts a `{prompt_file}` placeholder, e.g. `--agent custom --cmd "mycli --prompt-file {prompt_file}"`. The prompt is written to a private temp file outside the repo, the placeholder inside the argv token is replaced with that path (no shell), stdin is left empty (the prompt is only in the file), and the file is deleted afterwards.

**Read-only enforcement.** `codex` runs in its CLI sandbox (`--sandbox read-only`). `claude` runs with `--permission-mode plan`, `--no-session-persistence`, and `--disallowedTools Edit,Write,NotebookEdit,Bash`. Because Bash is disallowed, the `claude` reviewer only reads files; it cannot run tests or git commands. `gemini` and `custom` get no CLI-level read-only flag; they rely on the prompt plus the post-run check. For every adapter, `review` snapshots `git status` (tracked changes and untracked files) before and after the reviewer runs and exits `2` if anything changed.

`codex`, `gemini`, and `custom` reviewers may run commands, and any new untracked file they leave behind (e.g. `__pycache__`) trips that snapshot. Set `PYTHONDONTWRITEBYTECODE=1` and keep a `.gitignore` that covers caches such as `.pytest_cache`.

**What the reviewer sees.** The diff, full commit messages (subject and body), and the optional PR body and issue URL. Lockfiles, binary files, SVGs, and single-file diffs over 20,000 chars are listed in `changed_files` with `+`/`-` counts, but their diff body is left out; the reviewer can read them from disk. Inline diffs are ordered prod, then test, then doc, then other files, so docs never push tests out of the 80,000-char total cap; past the cap an explicit truncation note follows.

**Review order.** The prompt asks the reviewer to work through, in order:

1. Precondition extraction, always, even when leaning `SHIP`: for the single narrowest bug the change targets, `niche_preconditions` lists only the non-default flags, config, states, platforms, or multi-step sequences that must all hold at once to hit it. No OR-scenarios from a multi-fix PR, and no ordinary runtime events (transient lock contention, network hiccups, normal restarts).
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
  "findings": [{"file": "...", "reason": "...", "fix": "..."}],
  "evidence_refs": []
}
```

Malformed output, empty output, or missing fields exit `2`. If the reviewer CLI fails and its stderr is empty, the error message includes the tail of its stdout (e.g. a CLI that prints a login error on stdout).

**Receipt.** `review_source` `"cli"`, `adapter`, `author_model` (`"unspecified"` under `--allow-unspecified-author`), `summary`, `caller_reachability`, `failure_mode_hits`, `findings`, `head_sha` of the live head, UTC `checked_at`, and `verdict` (`FIX_FIRST` is stored as `FIX`). With `--issue-url` it also records `existing_issue_url`, `existing_issue_author` (from `--issue-author`), and `repo`.

**Refusals (exit `2`).** Before the reviewer runs: a missing or placeholder `--author-model` without `--allow-unspecified-author`, `--issue-author` without `--issue-url`, a dirty tracked worktree with `--head HEAD`, unbalanced `--cmd` quoting, an invalid `--model`, a system temp dir inside the repo without `--out`, or an `--out` whose parent directory does not exist. After it runs: any file changed or created during review, whatever the `--head` spelling. On timeout the reviewer process is killed.

</details>

<details>
<summary>Full rule reference (check &amp; verify)</summary>

**`no-slop-pr check` rules**

- **Base-branch config lock**: reads `.no-slop-pr.yml` from `<base>:.no-slop-pr.yml` via `git show`, never the untrusted PR branch. Modifying `.no-slop-pr.yml` in a PR fails with `CONFIG_CHANGED_IN_DIFF` (downgraded to a warning only when an operator explicitly passes `--config <path>`).
- **Diff budgets & smart classification**: separates `prod`, `test`, `doc`, and excluded `meta` files (lockfiles `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `uv.lock`, `cargo.lock`, `go.sum`, `poetry.lock`, `gemfile.lock`, `composer.lock`, `bun.lock`, `bun.lockb`, plus `.github/workflows/*.yml` and `.yaml`). Pure `R100` renames skip budgets; rename+edit inspects only edited lines. Ships two profiles: `oss-pr` (strict default) and `internal-dev` (uncapped lines, non-blocking `SLICE_SUGGESTED` above `+400` net prod lines or `>10` prod files).
- **Obvious weakened-test detection**: catches deleted assertions, assertions hidden under newly added `if` branches (e.g. `if False:`), strict-to-weak downgrades (`toBe` -> `not.toBeNull()` / `toBeDefined()`, `assertEqual` -> `assertIsNotNone` / `assertTrue(ident)`, self-comparisons), deleted test files with assertions, test files renamed out of discovery (`test_a.py` -> `disabled_a.py`), and added `.skip` / `.only` / `@pytest.mark.skip` / `t.Skip` / `#[ignore]` (`TEST_SKIP_OR_ONLY_ADDED`). Playwright-style conditional runtime skips (`test.skip(condition, 'reason')`, `it.skip(condition, 'reason')`, `test.fixme(condition, 'reason')`) only warn with `TEST_CONDITIONAL_SKIP_ADDED`; unconditional skips (`test.skip()`, `test.skip('name', fn)`, `describe.skip`, `test.skip(true, ...)`) still fail.
- **Flaky sleeps in tests**: flags `time.sleep` / `time.Sleep`, AST-resolved Python aliases (`import time as _t; _t.sleep(...)`, `from time/asyncio import sleep`), non-zero `asyncio.sleep`, single-line `new Promise(...setTimeout...)`, `page.waitForTimeout`, `std::thread::sleep`, `tokio::time::sleep`, and `Thread.sleep` (respects `--fake-timers` and fake-timer setup at `--head`).
- **Split secret, local-path, and AI-trailer scans**: independent `block_secrets` and `block_local_paths` toggles (both default `true`; legacy `block_secrets_and_paths` supported), scanning diffs, commits, and `--draft` files for secret token prefixes (`ghp_`/`gho_`/`ghu_`/`ghs_`/`ghr_`/`github_pat_`, `sk-*`, `AKIA*`/`ASIA*`, `xox[baprs]-`, and PEM `PRIVATE KEY` headers), local home-directory paths on macOS, Linux, and Windows (allowing standard container dirs `/home/node/`, `/home/runner/`, `/home/vscode/`, `/home/app/`), AI `Co-Authored-By` / `Generated with` trailers (allowing `dependabot[bot]` and UI comments like `created by cursor drag`), plus `extra_blocked_patterns`.
- **Historical range audits**: pass `--base <from> --head <to>` to audit past commits directly; dirty-worktree checks skip automatically when `--head` is not literal `HEAD`.

**`no-slop-pr verify` rules**

- **Receipt schema & freshness**: validates a slim external JSON receipt (zero numeric pseudo-scores): exact live `HEAD` SHA (40-char SHA-1 or 64-char SHA-256), `verdict == "SHIP"`, distinct normalized model family (strips provider paths, Bedrock prefixes such as `us.`/`eu.`/`ap.`/`global.` + provider, `[...]` context tags, and date suffixes; maps `opus`/`sonnet`/`haiku`/`fable` -> `claude`), freshness (`<= 6h` default, rejecting timestamps `> 5m` in the future), cold-path cap (`<= 1` precondition unless backed by a `https://github.com/<repo>/issues/<n>` URL matching `repo` with a non-self author), non-empty `evidence_refs`, receipt untracked in git, and runs `check` unless `--skip-check` is passed. `caller_reachability` must be `verified`, `unverified`, or `unreachable` (`INVALID_CALLER_REACHABILITY`); `unverified` warns `CALLER_REACHABILITY_UNVERIFIED`; `SHIP` with `unreachable` fails `UNREACHABLE_SHIP_CONTRADICTION`, and `SHIP` with `correctness_bug` in `failure_mode_hits` fails `BUG_HIT_SHIP_CONTRADICTION`. When `require_distinct_reviewer_model` is `true`, empty, `unspecified`, `unknown`, `none`, or `n/a` model ids count as missing (`MISSING_AUTHOR_MODEL` / `MISSING_REVIEWER_MODEL`).
- **Self-declared trust boundary**: `author_model`, `reviewer_model`, and `existing_issue_author` are self-declared consistency checks without cryptographic proof of independent review or authorship. `verify` confirms a valid `SHIP` receipt matches `HEAD`; it cannot stop a dishonest reviewer from rubber-stamping.

</details>

## Why not X?

| Tool | Role & where it runs | What it checks |
| --- | --- | --- |
| `peakoss/anti-slop` | Maintainer-side GitHub Action | Rejects low-signal PRs after arrival (size, templates, metadata, contributor history) |
| `duriantaco/skylos` | Local CLI & PR gate | Multi-language AST scanner for dead code, deleted/skipped tests, security issues, hallucinated packages, and secrets |
| `miqdadbadjuber/anti-slop` / `dmmulroy/anti-slop` | Agent rulebook / TS Oxlint rules | Filters generic AI UI/copy (`miqdadbadjuber`) or low-signal TS/JS AST patterns (`dmmulroy`) |
| **`no-slop-pr`** | **Contributor-side agent review + pre-push gate** | Judgment review through your local `claude` / `codex` / `gemini` CLI with a `HEAD`-bound receipt; zero-dep static floor (Python stdlib only) for diff budgets, weakened tests, aliased sleeps, leaks, and base-branch config lock |

## Origin & Real Dogfood

These rules grew out of real upstream PR submissions and adversarial cross-model review. Replaying `no-slop-pr check --base <prev> --head <commit>` across the history of a long-running private service repo exposed two v0.1.0 gaps fixed in v0.1.1:

- **Aliased sleep bypass**: `import time as _t; _t.sleep(0.05)` slipped past regex matching, so v0.1.1 added stdlib `ast` import resolution for Python tests.
- **Secrets vs. local paths**: legitimate machine paths in a single-machine private repo clashed with secret checks, so v0.1.1 split `block_secrets` and `block_local_paths`.

## Known Limitations

- Static checks cannot judge intent or necessity. That is why `review` exists.
- Review output is self-declared by the reviewer model. It is not cryptographically attested.
- A reviewer can be wrong. It can pass slop or flag a fine change. In early live trials, the agent reviewer stamped `SHIP` on real PRs that maintainers closed without merging, because it lacked context. That is why the prompt now forces precondition extraction and caller reachability first. Review is a judgment aid, not a guarantee.
- The model family check relies on declared model ids (`--author-model` and the reviewer's `reviewer_model`).
- `check` has known static blind spots. They are listed below and kept as tests.
- Repos that require a doc file in every diff (e.g. a test registry markdown) fail with `UNALLOWED_DOC_CHANGES` under `oss-pr`. Use `checks.ignore_paths` or `budget.allow_doc_changes`.

<details>
<summary>Eval results &amp; known blind spots</summary>

No 100% detection claim. The `eval/` fixtures are synthetic. They were written alongside the rules as regression and contract checks. They are not an empirical detection rate on unseen external PRs.

| Suite (`eval/`) | Count | Result |
| --- | --- | --- |
| Synthetic static rule regressions | 11 | `11/11` exact error codes |
| Receipt checker policy suite | 6 | `6/6` exact error codes |
| Clean control fixtures | 9 | `9/9` pass (`0` false positives) |
| Explicit known misses (expected `PASS`) | 8 | `8/8` documented blind spots |

**8 explicit known misses kept openly in `eval/cases.py`:**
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

</details>

## Configuration & Setup

<details>
<summary><code>.no-slop-pr.yml</code></summary>

Loaded from `<base>:.no-slop-pr.yml`. Uses a minimal validated YAML subset (top-level keys, 2-level section maps, inline/block string lists, booleans, `null`, numbers, UTF-8 BOM, `#` comments) and fails fast on unknown keys, empty scalar values, or unsupported YAML syntax. See [.no-slop-pr.example.yml](.no-slop-pr.example.yml) for the full example. If your repo requires a doc file in every diff (e.g. a test registry markdown), add it to `checks.ignore_paths` or set `budget.allow_doc_changes: true`.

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

checks:
  block_weakened_tests: true
  block_flaky_sleep_in_tests: true
  block_secrets: true
  block_local_paths: true     # private single-machine repos can set false
  block_ai_trailers: true
  extra_blocked_patterns: []
  ignore_paths: []            # optional glob/prefix exclusions

verify:
  require_distinct_reviewer_model: true
  max_receipt_age_hours: 6
  max_niche_preconditions_without_issue: 1
```

</details>

<details>
<summary>Pre-push hook</summary>

Run `no-slop-pr init --hook` or copy [hooks/pre-push.example](hooks/pre-push.example) to `.git/hooks/pre-push`. `init` never overwrites existing files or broken symlinks without `--force`. Set `NO_SLOP_PR_SKIP=1` only to bypass WIP backup pushes.

</details>

<details>
<summary>GitHub Actions</summary>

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

</details>

<details>
<summary>Install from source &amp; run tests</summary>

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

## Non-Goals

- Replacing your coding agent, IDE, or issue tracker
- Auto-merging pull requests without human review
- Proving semantic test equivalence, runtime correctness, or cryptographic model authorship

## Found a bypass?

If your agent slips past a check, [open an issue](https://github.com/Ethan-Wang-dev/no-slop-pr/issues/new) with a minimal diff snippet. Confirmed bypasses go straight into `eval/` as regression cases or documented blind spots.

## Roadmap

Shipped in `v0.2.0`: `no-slop-pr review` with local agent CLIs and `HEAD`-bound receipts.

Next:

- JS/TS aliased sleep detection (beyond single-line `setTimeout` regex)
- Reusable composite GitHub Action for one-line PR workflows
- PyPI package release (`uvx no-slop-pr` / `pipx install no-slop-pr`)

## License

[MIT](LICENSE)
