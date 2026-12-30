# no-slop-pr

A lightweight, zero-dependency Python pre-push quality gate for developers using AI coding agents.

Most anti-slop tools help **maintainers** reject bad pull requests after they arrive. `no-slop-pr` sits on the **contributor side** — catching diff bloat, obvious test weakening, flaky sleeps, secret/path/AI-trailer leaks, config tampering, and stale or malformed review receipts **before** `git push` or `gh pr create`.

## Requirements & Install

- Python 3.10+ (standard library only, **zero third-party runtime dependencies**)
- `git` in `PATH`

```sh
# Run directly with uvx (zero install)
uvx --from git+https://github.com/Ethan-Wang-dev/no-slop-pr.git no-slop-pr check

# Or install globally with pipx
pipx install git+https://github.com/Ethan-Wang-dev/no-slop-pr.git

# Or install editable from a local checkout
pip install --no-build-isolation -e .

# Or run from a checkout with zero installation
PYTHONPATH=src python3 -m no_slop_pr --help
```

## Why not X?

| Tool | Role & where it runs | What it checks |
| --- | --- | --- |
| `peakoss/anti-slop` | Maintainer-side GitHub Action | Rejects low-signal PRs after arrival (size, templates, metadata, contributor history) |
| `duriantaco/skylos` | Local CLI & PR gate | Multi-language AST scanner for dead code, deleted/skipped tests, security issues, hallucinated packages, and secrets |
| `miqdadbadjuber/anti-slop` / `dmmulroy/anti-slop` | Agent rulebook / TS Oxlint rules | Filters generic AI UI/copy (`miqdadbadjuber`) or low-signal TS/JS AST patterns (`dmmulroy`) |
| **`no-slop-pr`** | **Contributor-side pre-push gate** | Zero third-party deps (Python stdlib only); configurable diff budgets, weakened-test/flaky-sleep/leak checks, base-branch tamper-resistant config, and optional `HEAD`-bound cross-review receipts |

## Quick Start

```sh
# 1. Generate a starter .no-slop-pr.yml and install a safe git pre-push hook
no-slop-pr init --hook

# 2. Run zero-token objective checks against your base branch (or any historical commit range)
no-slop-pr check
no-slop-pr check --draft pr-body.md --json
no-slop-pr check --base <from-ref> --head <to-ref>

# 3. Print the slim independent-review receipt template (store outside git)
no-slop-pr verify --template > /tmp/review-receipt.json

# 4. Verify review receipt + live HEAD SHA + objective checks together
no-slop-pr verify --receipt /tmp/review-receipt.json
```

Exit codes: `0` = `PASS`, `1` = gate `FAIL`, `2` = CLI usage, config, or git error.

## Two Thin Layers

### 1. `no-slop-pr check` (objective, zero-token, default)

Inspects rename-aware `git diff --numstat -M`, `git diff -U0 -M`, commit messages, and optional `--draft <file>` texts directly:

- **Tamper-resistant config loading**: `.no-slop-pr.yml` is read from `<base>:.no-slop-pr.yml` via `git show`, never from the untrusted PR branch; modifying `.no-slop-pr.yml` in a PR fails with `CONFIG_CHANGED_IN_DIFF` (unless an operator explicitly passes `--config <path>`, which downgrades it to a warning).
- **File classification & diff budgets**: separates `prod`, `test`, `doc`, and excluded `meta` files (common lockfiles such as `package-lock.json`/`Cargo.lock`/`go.sum` and `.github/workflows/*.yml`). Pure `R100` renames are excluded from budgets and weakened-test checks; rename+edit diffs inspect only the edited lines.
- **Obvious weakened-test detection**: uses a hunk-line-counted diff parser to catch deleted assertions without replacement, assertions hidden under newly added `if` branches (e.g. `if False:`), obvious strict-to-weak downgrades (`toBe(...)` -> `not.toBeNull()`/`toBeDefined()`, `assertEqual` -> `assertIsNotNone`/`assertTrue(ident)`, self-comparisons), deleted test files with assertions, test files renamed out of test discovery (e.g. `test_a.py` -> `disabled_a.py`, `a.test.ts.bak`), and newly added `.skip` / `.only` / `@pytest.mark.skip` / `t.Skip` / `#[ignore]` directives. Note: guarding an existing assertion with a platform/env `if` (e.g. `if sys.platform != "win32":`) also triggers `WEAKENED_EXISTING_TEST` conservatively by design.
- **Flaky sleeps in tests**: flags newly added `time.Sleep`, `time.sleep`, Python aliased/imported sleeps (`import time as _t; _t.sleep(...)`, `from time import sleep; sleep(...)`, `from asyncio import sleep as a_sleep; await a_sleep(...)`, while still allowing `0`/`0.0` async yields), non-zero `asyncio.sleep`, single-line `new Promise(...setTimeout...)`, `page.waitForTimeout`, `std::thread::sleep`, `tokio::time::sleep`, and `Thread.sleep` (respecting `--fake-timers` and non-comment fake-timer setup at the inspected `--head` ref).
- **Split secret, local-path, and AI-trailer scans**: separate `block_secrets` and `block_local_paths` toggles (both default `true`, with legacy `block_secrets_and_paths` still accepted). Scans for `/Users/<name>/`, `/home/<name>/` (excluding standard container dirs `/home/node/`, `/home/runner/`, `/home/vscode/`, `/home/app/`), `C:\Users\<name>\`, common token prefixes (`ghp_`, `github_pat_`, `sk-`, `AKIA`, `xox*`, private keys), AI `Co-Authored-By` / `Generated with` trailers (without blocking `dependabot[bot]` or UI comments like `created by cursor drag`), plus user-configured `extra_blocked_patterns`.
- **Historical commit audits (`--head <ref>`)**: pass `--base <from> --head <to>` to audit past commits or CI ranges directly without detached clones; dirty-worktree checks are skipped automatically whenever a non-literal-`HEAD` ref is passed to `--head` (e.g. a SHA, branch name, or `HEAD~1`).

### 2. `no-slop-pr verify` (optional independent cross-review gate)

Validates a slim JSON receipt (7 required fields + 3 optional fields, no numeric pseudo-scores) stored outside git:

- Required fields: `head_sha` (40-char SHA-1 or 64-char SHA-256 matching live `HEAD`), `verdict` (`SHIP` | `FIX` | `DROP`), `author_model`, `reviewer_model`, `checked_at` (ISO-8601 UTC), `niche_preconditions`, `evidence_refs`.
- Optional fields: `repo` (`owner/repo`), `existing_issue_url` (must match `^https://github\.com/<repo>/issues/\d+$`), `existing_issue_author`.
- Enforces exact `HEAD` binding, `verdict == "SHIP"`, distinct normalized model family (strips provider/Bedrock prefixes like `us.anthropic.`, `[...]` context tags, and date suffixes; maps shorthand aliases like `opus`/`sonnet`/`fable` -> `claude`), freshness (`<= max_receipt_age_hours`, default `6h`), cold-path cap (`len(niche_preconditions) <= 1` unless backed by a matching GitHub issue URL with a non-self author), non-empty `evidence_refs`, receipt not tracked in git, and runs `check` automatically unless `--skip-check` is passed.
- **Trust boundary**: `author_model`, `reviewer_model`, and `existing_issue_author` are self-declared consistency checks, **not** cryptographic proof of independent review or issue authorship. `verify` ensures a valid `SHIP` receipt exists for this exact `HEAD`; it cannot stop a dishonest reviewer from rubber-stamping.

## Profiles & `.no-slop-pr.yml`

- **`oss-pr`** (default): strict minimal diff budgets (`prod net <= 35`, `prod added <= 65`, `test net <= 90`, `test added <= 130`, `allow_doc_changes: false`, `require_prod_files: true`).
- **`internal-dev`**: uncapped hard line budgets, `allow_doc_changes: true`, `require_prod_files: false` (doc-only diffs emit zero `ZERO_PROD_FILES` warnings), with a non-blocking `SLICE_SUGGESTED` warning above `+400` net prod lines or `>10` prod files, while keeping all weakened-test, flaky-sleep, binary, secret, local-path, config-tamper, and AI-trailer checks active. Private single-machine repos can set `checks.block_local_paths: false` while keeping `checks.block_secrets: true`.

See [.no-slop-pr.example.yml](.no-slop-pr.example.yml) for supported keys. The built-in parser handles a minimal validated YAML subset (top-level scalars, 2-level section maps, inline/block string lists, booleans, `null`, numbers, UTF-8 BOM, `#` comments) and fails fast on unknown keys, empty scalar values, or unsupported YAML constructs.

Copy [hooks/pre-push.example](hooks/pre-push.example) to `.git/hooks/pre-push` or run `no-slop-pr init --hook` (never overwrites existing files or broken symlinks without `--force`; set `NO_SLOP_PR_SKIP=1` to bypass WIP backup pushes).

## Real Dogfood Example

Running `no-slop-pr check --base <prev> --head <commit>` across historical commits of an always-on bot repository exposed two concrete gaps in v0.1.0 that directly shaped v0.1.1:

1. **Aliased sleep bypass**: a test file wrote `import time as _t; _t.sleep(0.05)` and slipped past regex-only `time.sleep` matching. v0.1.1 parses Python test imports via stdlib `ast` at the target `--head` ref to catch module aliases and direct `from time/asyncio import sleep` bindings while still allowing `0` async yields and ignoring comments/method calls.
2. **Secrets vs. local paths**: a private single-machine repo legitimately contained absolute machine paths in config/docs, which collided with the combined secret+path switch. Splitting `block_secrets` and `block_local_paths` lets single-machine repos disable local-path checks without turning off secret scanning or stuffing code paths into `ignore_paths`.

## Verification Suites & Honest Limitations

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 eval/run_replay.py
```

- **Unit tests (`tests/`)**: deterministic `unittest` suite on real temporary git repositories (zero `sleep`), covering config loading, tamper prevention, renames, non-ASCII paths, diff-header spoofing, weakened-test heuristics, leak false positives, SHA-256 repos, strict GitHub issue URLs, and CLI exit codes.
- **Synthetic static rule regression suite (`eval/`, 11 fixtures)**: hand-written fixtures asserting exact expected error codes for each static rule — all 11 match exact expected codes.
- **Receipt checker policy suite (`eval/`, 6 fixtures)**: confirms `verify` rejects `FIX`/`DROP` verdicts, mismatched `HEAD`, same model family (`opus-5` vs `sonnet-5`), stale receipts/empty evidence, and `>1` niche precondition with an invalid issue URL. `no-slop-pr` does **not** detect over-engineering or public-contract regressions itself — the reviewer does; `verify` checks receipt consistency against `HEAD`.
- **Clean control fixtures (`eval/`, 8 fixtures)**: 8 hand-written clean fixtures (including pure `git mv` renames, `/home/node/app`, `dependabot[bot]`, lockfiles, fake timers, and `internal-dev` `SLICE_SUGGESTED` warning) — 0 false positives.
- **Explicit known misses (`eval/`, 8 expected-PASS fixtures)**: kept openly in `eval/cases.py` to document static blind spots:
  1. Early `return` inserted before existing assertions in a test
  2. Semantically weaker replacement written with strict assertion syntax (e.g. `assert f(21) == 42` -> `assert len(str(f(21))) >= 1` or `toBe(5)` -> `toBeGreaterThan(-1)`)
  3. Multi-line `new Promise((r) => { setTimeout(r, 200); })`
  4. Wrapping an existing assertion in `while False:`
  5. Wrapping an existing assertion in an empty loop (`for _ in []:`)
  6. Swallowing failures via `try: ... except AssertionError: pass`
  7. Moving an existing assertion into an uncalled nested helper (`def _x():`)
  8. Renaming a test function out of discovery (`def test_b` -> `def _test_b`) without deleting assertions
- **Additional static sleep blind spots** (not separate `eval/` fixtures): runtime rebinding (`t = time; t.sleep(1)`), dynamic lookup (`getattr(time, "sleep")(1)`), third-party async sleep libraries (`trio.sleep` / `anyio.sleep`), and aliased Python sleeps in files with syntax errors or deeply nested ASTs that fall back to line-based regex matching.

> These `eval/` fixtures were written alongside the rules as regression and contract checks; they are **not** an empirical detection-rate measurement on unseen external PRs.

## Non-Goals

- Replacing your coding agent, IDE, or issue tracker
- Auto-merging pull requests without human review
- Proving semantic test equivalence, runtime correctness, or cryptographic model authorship

## License

[MIT](LICENSE)
