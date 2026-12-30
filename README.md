# no-slop-pr

A lightweight, zero-dependency Python pre-push quality gate for developers using AI coding agents.

Most anti-slop tools help **maintainers** reject bad pull requests after they arrive. `no-slop-pr` sits on the **contributor side** — catching diff bloat, weakened existing tests, flaky sleeps, secret/path/AI-trailer leaks, stale review receipts, and cold multi-precondition patches **before** `git push` or `gh pr create`.

## Requirements & Install

- Python 3.10+ (standard library only, **zero third-party runtime dependencies**)
- `git` in `PATH`

```sh
# Editable install (exposes the `no-slop-pr` console script)
pip install --no-build-isolation -e .

# Or run directly from a checkout with zero installation
PYTHONPATH=src python3 -m no_slop_pr --help
```

## Quick Start

```sh
# 1. Generate a starter .no-slop-pr.yml and install a safe git pre-push hook
no-slop-pr init --hook

# 2. Run zero-token objective checks against your base branch
no-slop-pr check
no-slop-pr check --draft pr-body.md --json

# 3. Print the slim independent-review receipt template (store outside git)
no-slop-pr template > /tmp/review-receipt.json

# 4. Verify review receipt + live HEAD SHA + objective checks together
no-slop-pr verify --receipt /tmp/review-receipt.json
```

Exit codes: `0` = `PASS`, `1` = gate `FAIL`, `2` = CLI usage, config, or git error.

## Two Thin Layers

### 1. `no-slop-pr check` (objective, zero-token, default)

Inspects `git diff --numstat`, `git diff -U0`, commit messages, and optional `--draft <file>` texts directly:

- **File classification & diff budgets**: separates `prod`, `test`, and `doc` files; enforces profile caps (`oss-pr` defaults: prod net `<= 35`, prod added `<= 65`, test net `<= 90`, test added `<= 130`, no unrequested doc edits, no binary files).
- **Real diff-level weakened-test detection**: scans test-file diff hunks for deleted assertions without replacement, strict-to-weak assertion downgrades (e.g. `toBe(...)` -> `toBeDefined()`), deleted test files with assertions, and newly added `.skip` / `.only` / `@pytest.mark.skip` / `t.Skip` / `#[ignore]` directives — while keeping clean assertion refactors and verbatim test moves safe.
- **Flaky sleeps in tests**: flags newly added `time.Sleep`, `time.sleep`, non-zero `asyncio.sleep`, `new Promise(...setTimeout...)`, `page.waitForTimeout`, `std::thread::sleep`, `tokio::time::sleep`, and `Thread.sleep` in test files (respecting `--fake-timers` and fake-timer file context such as `vi.useFakeTimers()`).
- **Secret, local-path, and AI-trailer scans**: generic defaults for `/Users/<name>/`, `/home/<name>/`, `C:\Users\<name>\`, common token prefixes (`ghp_`, `github_pat_`, `sk-`, `AKIA`, `xox*`, private key blocks), AI `Co-Authored-By` / `Generated with` trailers, plus user-defined `extra_blocked_patterns`.

### 2. `no-slop-pr verify` (optional independent cross-review gate)

Validates a slim JSON receipt (~7 required fields, no inflated numeric scores) written by an independent reviewer outside git:

- Required fields: `head_sha`, `verdict` (`SHIP` | `FIX` | `DROP`), `author_model`, `reviewer_model`, `checked_at` (ISO-8601 UTC), `niche_preconditions`, `evidence_refs`.
- Optional fields: `existing_issue_url`, `existing_issue_author`, `repo`, `draft_files`, `author_session_id`, `reviewer_session_id`.
- Enforces: exact live `HEAD` SHA match (any post-review commit invalidates the receipt), `verdict == "SHIP"`, distinct author vs. reviewer model (with optional cross-family normalization), freshness (`<= max_receipt_age_hours`, default `6h`), cold-path precondition cap (`len(niche_preconditions) <= 1` unless backed by a third-party `existing_issue_url`), non-empty `evidence_refs`, receipt not tracked in git, and runs `check` automatically unless `--skip-check` is passed.

## Profiles & `.no-slop-pr.yml`

- **`oss-pr`** (default): strict minimal diff budgets, `allow_doc_changes: false`, `require_prod_files: true`.
- **`internal-dev`**: uncapped line budgets by default, `allow_doc_changes: true`, `require_prod_files: false`, while keeping all weakened-test, flaky-sleep, binary, secret/path, and AI-trailer guards active.

See [.no-slop-pr.example.yml](.no-slop-pr.example.yml) for all supported keys. The built-in parser intentionally supports a clean, validated YAML subset (top-level scalars, 2-level section maps, inline/block string lists, booleans, `null`, numbers, and `#` comments) and fails fast with line numbers on unknown keys or unsupported YAML constructs.

Copy [hooks/pre-push.example](hooks/pre-push.example) to `.git/hooks/pre-push` or run `no-slop-pr init --hook` (never overwrites existing config or hooks without `--force`).

## Verification & Historical Replay Benchmark

Run the deterministic unit test suite and real temporary-repo replay benchmark:

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 eval/run_replay.py
```

Measured v0.1 results on 20 real temporary git repositories derived from anonymized open-source merged and rejected/closed PR patterns (12 failure archetypes + 8 merged positive controls):

| Layer | Historical Failures Blocked | Good Controls False Positives |
| --- | --- | --- |
| `no-slop-pr check` alone (zero-token static) | **6 / 12 (50.0%)** | **0 / 8 (0.0%)** |
| `no-slop-pr check + verify` (with cross-review receipt) | **12 / 12 (100.0%)** | **0 / 8 (0.0%)** |

Unit tests: **35 / 35 passing** (zero `sleep`, real temp git repositories).

### Explicit Limitations (Blind Spots)

`no-slop-pr` is honest about what static tooling and receipt checks **cannot** prove:

1. **Static `check` cannot evaluate premise validity or design taste**: cold multi-precondition rarity, over-engineering within line budgets, and unasked public-contract shifts slip past `check` alone (6/12 replay failures required `verify`).
2. **`verify` cannot stop a dishonest reviewer**: it binds the receipt to exact `HEAD`, timestamp freshness, distinct models, cold-path caps, and non-empty evidence refs, but cannot prove the reviewer actually read the diff or ran the repro.
3. **Test-diff heuristics are syntactic, not semantic**: they catch deleted assertions, `.skip`/`.only`, and naive truthiness downgrades, but cannot prove a rewritten assertion preserves equal behavioral coverage.
4. **Runtime correctness, subtle concurrency races, and upstream maintainer preferences** remain outside static pre-push checks.

## Non-Goals

- Replacing your coding agent, IDE, or issue tracker
- Auto-merging pull requests without human review
- Acting as an AI-authorship detector (the goal is signal and reliability, not banning AI)

## License

[MIT](LICENSE)
