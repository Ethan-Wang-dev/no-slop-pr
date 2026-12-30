<div align="center">

# no-slop-pr

<p><strong>English</strong> · <a href="README.zh-CN.md">简体中文</a></p>

**Maintainers block AI slop PRs. We ship PRs with zero AI slop.**

[![CI](https://github.com/Ethan-Wang-dev/no-slop-pr/actions/workflows/ci.yml/badge.svg)](https://github.com/Ethan-Wang-dev/no-slop-pr/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab.svg)
![Zero deps](https://img.shields.io/badge/deps-0%20%28stdlib%20only%29-2ea043.svg)
[![llms.txt](https://img.shields.io/badge/llms.txt-agent--ready-6e5494.svg)](llms.txt)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/demo-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/demo-light.svg">
  <img alt="How no-slop-pr works: AI Coding Agent -> no-slop-pr check (0 token: diff budget, tests and flaky sleeps, secrets and leaks; fails to fix locally) -> no-slop-pr verify (cross-model: HEAD SHA bound, distinct reviewer, no cold edge cases; fails to drop or rework) -> Clean PR ready to review and merge on GitHub" src="assets/demo-light.svg" width="820">
</picture>

<sub>For AI agents: read <a href="llms.txt"><code>llms.txt</code></a> for exact flags, config keys, exit codes, and trust boundaries.</sub>

</div>

## Quick Start

Requires Python 3.10+ (standard library only, zero third-party runtime dependencies) and `git` in `PATH`.

```sh
# Run directly with uvx (zero install)
uvx --from git+https://github.com/Ethan-Wang-dev/no-slop-pr.git no-slop-pr check

# Or install globally with pipx
pipx install git+https://github.com/Ethan-Wang-dev/no-slop-pr.git

# Starter .no-slop-pr.yml + safe git pre-push hook
no-slop-pr init --hook
no-slop-pr check
no-slop-pr check --draft pr-body.md --json
no-slop-pr check --base <from-ref> --head <to-ref>
```

Exit codes: `0` = `PASS`, `1` = gate `FAIL`, `2` = CLI usage, config, or git error.

**Or paste this into your agent:**

```text
Read https://raw.githubusercontent.com/Ethan-Wang-dev/no-slop-pr/main/llms.txt first.
Before pushing or opening a PR, run:
  uvx --from git+https://github.com/Ethan-Wang-dev/no-slop-pr.git no-slop-pr check
Fix any reported errors in code, tests, commits, or drafts. Never edit `.no-slop-pr.yml`,
pass `--no-config`, or set `NO_SLOP_PR_SKIP=1` to silence failures.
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
| **Contributors** | Catches niche preconditions and weak review habits via `verify` before hitting GitHub — built from [80 merged external code PRs across 9 open-source repos](https://github.com/search?q=is%3Apr+is%3Amerged+author%3AEthan-Wang-dev+-user%3AEthan-Wang-dev+-repo%3Alegeling%2Fawesome-codex-pet&type=pullrequests) (checked 2026-12-30) |

## Why not X?

| Tool | Role & where it runs | What it checks |
| --- | --- | --- |
| `peakoss/anti-slop` | Maintainer-side GitHub Action | Rejects low-signal PRs after arrival (size, templates, metadata, contributor history) |
| `duriantaco/skylos` | Local CLI & PR gate | Multi-language AST scanner for dead code, deleted/skipped tests, security issues, hallucinated packages, and secrets |
| `miqdadbadjuber/anti-slop` / `dmmulroy/anti-slop` | Agent rulebook / TS Oxlint rules | Filters generic AI UI/copy (`miqdadbadjuber`) or low-signal TS/JS AST patterns (`dmmulroy`) |
| **`no-slop-pr`** | **Contributor-side pre-push gate** | Zero third-party deps (Python stdlib only); diff budgets, weakened-test / aliased-sleep / leak checks, base-branch config lock, and optional `HEAD`-bound cross-review receipts |

## Core Workflow: Hard Gate + Cross-Model Receipt

### 1. `no-slop-pr check` — hard gate (objective, zero-token, default)

- **Base-branch config lock**: loads rules from `<base>` and blocks PRs editing `.no-slop-pr.yml`.
- **Diff budgets**: caps `prod` and `test` sprawl while skipping lockfiles and pure renames.
- **Test integrity**: catches weakened assertions, skipped tests, renamed test files, and aliased sleeps.
- **Leaks & history**: blocks secrets, local paths, and AI trailers across commits, drafts, and ranges.

### 2. `no-slop-pr verify` — cross-model receipt (optional)

```sh
no-slop-pr verify --template > /tmp/review-receipt.json
no-slop-pr verify --receipt /tmp/review-receipt.json
```

- **Live `HEAD` binding**: confirms an untracked JSON `SHIP` receipt matches the exact current commit SHA.
- **Cross-model & freshness checks**: enforces distinct reviewer model families, receipt age limits, and cold-path caps.
- **Honest boundary**: validates self-declared schema consistency and runs `check`; cannot cryptographically prove independent review.

<details>
<summary>Full rule reference (check &amp; verify)</summary>

**`no-slop-pr check` rules**

- **Base-branch config lock**: reads `.no-slop-pr.yml` from `<base>:.no-slop-pr.yml` via `git show`, never the untrusted PR branch. Modifying `.no-slop-pr.yml` in a PR fails with `CONFIG_CHANGED_IN_DIFF` (downgraded to a warning only when an operator explicitly passes `--config <path>`).
- **Diff budgets & smart classification**: separates `prod`, `test`, `doc`, and excluded `meta` files (lockfiles `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `uv.lock`, `cargo.lock`, `go.sum`, `poetry.lock`, `gemfile.lock`, `composer.lock`, `bun.lock`, `bun.lockb`, plus `.github/workflows/*.yml` and `.yaml`). Pure `R100` renames skip budgets; rename+edit inspects only edited lines. Ships two profiles: `oss-pr` (strict default) and `internal-dev` (uncapped lines, non-blocking `SLICE_SUGGESTED` above `+400` net prod lines or `>10` prod files).
- **Obvious weakened-test detection**: catches deleted assertions, assertions hidden under newly added `if` branches (e.g. `if False:`), strict-to-weak downgrades (`toBe` -> `not.toBeNull()` / `toBeDefined()`, `assertEqual` -> `assertIsNotNone` / `assertTrue(ident)`, self-comparisons), deleted test files with assertions, test files renamed out of discovery (`test_a.py` -> `disabled_a.py`), and added `.skip` / `.only` / `@pytest.mark.skip` / `t.Skip` / `#[ignore]`.
- **Flaky sleeps in tests**: flags `time.sleep` / `time.Sleep`, AST-resolved Python aliases (`import time as _t; _t.sleep(...)`, `from time/asyncio import sleep`), non-zero `asyncio.sleep`, single-line `new Promise(...setTimeout...)`, `page.waitForTimeout`, `std::thread::sleep`, `tokio::time::sleep`, and `Thread.sleep` (respects `--fake-timers` and fake-timer setup at `--head`).
- **Split secret, local-path, and AI-trailer scans**: independent `block_secrets` and `block_local_paths` toggles (both default `true`; legacy `block_secrets_and_paths` supported), scanning diffs, commits, and `--draft` files for secret token prefixes (`ghp_`/`gho_`/`ghu_`/`ghs_`/`ghr_`/`github_pat_`, `sk-*`, `AKIA*`/`ASIA*`, `xox[baprs]-`, and PEM `PRIVATE KEY` headers), local home-directory paths (`/Users/<user>/`, `/home/<user>/`, `C:\Users\<user>\`, allowing standard container dirs `/home/node/`, `/home/runner/`, `/home/vscode/`, `/home/app/`), AI `Co-Authored-By` / `Generated with` trailers (allowing `dependabot[bot]` and UI comments like `created by cursor drag`), plus `extra_blocked_patterns`.
- **Historical range audits**: pass `--base <from> --head <to>` to audit past commits directly; dirty-worktree checks skip automatically when `--head` is not literal `HEAD`.

**`no-slop-pr verify` rules**

- **Receipt schema & freshness**: validates a slim external JSON receipt (7 required fields + 3 optional, zero numeric pseudo-scores): exact live `HEAD` SHA (40-char SHA-1 or 64-char SHA-256), `verdict == "SHIP"`, distinct normalized model family (strips provider paths, Bedrock prefixes such as `us.`/`eu.`/`ap.`/`global.` + provider, `[...]` context tags, and date suffixes; maps `opus`/`sonnet`/`haiku`/`fable` -> `claude`), freshness (`<= 6h` default, rejecting timestamps `> 5m` in the future), cold-path cap (`<= 1` precondition unless backed by a `https://github.com/<repo>/issues/<n>` URL matching `repo` with a non-self author), non-empty `evidence_refs`, receipt untracked in git, and runs `check` unless `--skip-check` is passed.
- **Self-declared trust boundary**: `author_model`, `reviewer_model`, and `existing_issue_author` are self-declared consistency checks without cryptographic proof of independent review or authorship. `verify` confirms a valid `SHIP` receipt matches `HEAD`; it cannot stop a dishonest reviewer from rubber-stamping.

</details>

## Origin & Real Dogfood

These rules grew out of real upstream PR submissions and adversarial cross-model review. Replaying `no-slop-pr check --base <prev> --head <commit>` across historical commits of an always-on bot repo exposed two v0.1.0 gaps fixed in v0.1.1:

- **Aliased sleep bypass**: `import time as _t; _t.sleep(0.05)` slipped past regex matching, so v0.1.1 added stdlib `ast` import resolution for Python tests.
- **Secrets vs. local paths**: legitimate machine paths in a single-machine private repo clashed with secret checks, so v0.1.1 split `block_secrets` and `block_local_paths`.

## Known Limitations

Static checks run fast with zero tokens, and their boundaries are explicit:

- **Semantic test weakening**: early `return`s, `try/except AssertionError`, empty loops, or weaker-but-strict assertions slip past static diff checks.
- **Dynamic or multi-line sleeps**: multi-line JS `setTimeout` promises, Python runtime rebinding (`t = time; t.sleep(1)`), `getattr`, and third-party async sleep libraries (`trio` / `anyio`) are outside static coverage.
- **Conservative guard trade-off**: wrapping an existing assertion in a platform or env `if` (e.g. `if sys.platform != "win32":`) triggers `WEAKENED_EXISTING_TEST` by design.
- **Self-declared receipts**: `verify` checks JSON structure, `HEAD` SHA binding, model-family separation, and freshness, with no cryptographic proof that an independent reviewer ran.

<details>
<summary>Eval breakdown &amp; 8 documented blind spots (eval/cases.py)</summary>

No 100% detection claim: `eval/` fixtures are regression and contract tests written alongside the rules. They do not measure empirical detection rates on unseen external PRs.

| Suite | Count | Result |
| --- | --- | --- |
| Unit tests (`tests/`, real temp git repos) | 34 | `34/34` pass |
| Synthetic static rule regressions (`eval/`) | 11 | `11/11` exact error codes |
| Receipt checker policy suite (`eval/`) | 6 | `6/6` exact error codes |
| Clean control fixtures (`eval/`) | 8 | `8/8` pass (`0` false positives) |
| Explicit known misses (`eval/`, expected `PASS`) | 8 | `8/8` documented blind spots |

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

</details>

## Configuration & Setup

<details>
<summary>Configuration (.no-slop-pr.yml)</summary>

Loaded from `<base>:.no-slop-pr.yml`. Uses a minimal validated YAML subset (top-level keys, 2-level section maps, inline/block string lists, booleans, `null`, numbers, UTF-8 BOM, `#` comments) and fails fast on unknown keys, empty scalar values, or unsupported YAML syntax. See [.no-slop-pr.example.yml](.no-slop-pr.example.yml).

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

Run `no-slop-pr init --hook` or copy [hooks/pre-push.example](hooks/pre-push.example) to `.git/hooks/pre-push`. `init` never overwrites existing files or broken symlinks without `--force`. Set `NO_SLOP_PR_SKIP=1` to bypass WIP backup pushes.

</details>

<details>
<summary>GitHub Actions (pull request check)</summary>

```yaml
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
      no-slop-pr check --profile internal-dev --base "origin/${BASE_REF}"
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

Planned for `v0.2`:

- External Agent CLI `review` runner (in progress) to invoke a distinct reviewer CLI and emit `verify` receipts
- Opt-in live merged-PR badge with zero markers or watermarks added to PR bodies
- JS/TS aliased sleep detection (beyond single-line `setTimeout` regex)
- Reusable composite GitHub Action for one-line PR workflows
- PyPI package release (`uvx no-slop-pr` / `pipx install no-slop-pr`)

## License

[MIT](LICENSE)
