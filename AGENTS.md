# AGENTS.md

Instructions for coding agents working on `no-slop-pr` `v0.6.0` (Python `>=3.10`, stdlib only).

## Commands

Run everything from the repository root.

```bash
# Full test suite
PYTHONPATH=src python3 -m unittest discover -s tests -v

# Architecture tests (expected: 7/7 OK)
PYTHONPATH=src python3 -m unittest tests.test_architecture -v

# Replay eval (expected: 53/53 exact matches)
PYTHONPATH=src python3 eval/run_replay.py

# Check the current diff with the tool itself
PYTHONPATH=src python3 -m no_slop_pr check --profile internal-dev --base origin/main
```

Build and install the wheel offline:

```bash
uv build --wheel --offline --out-dir /tmp/no-slop-pr-dist
# Without uv:
pip wheel --no-build-isolation --no-deps -w /tmp/no-slop-pr-dist .

pip install --no-deps --no-index /tmp/no-slop-pr-dist/no_slop_pr-0.6.0-py3-none-any.whl
```

The replay set has 13 synthetic static cases, 6 receipt policy cases, 9 clean controls, 8 documented misses, 12 v0.5.x evidence/repro/boundary cases, and 5 v0.6.0 contract cases.
A 53/53 result means every case matches its recorded expectation. It is not a detection rate.

## Before You Finish

1. Run the full test suite, the replay eval, and `check` with the commands above.
2. If you changed packaging, `skills/`, or `hooks/`, build and install the wheel.
3. If you changed a CLI flag or config key, update `README.md`, `README.zh-CN.md`, and `llms.txt` in the same diff.
4. Report failing commands with their output. Do not change expected results to hide a regression.

## Architecture

Imports point down only: Layer 2 -> Layer 1 -> Layer 0.

| Layer | Modules under `src/no_slop_pr/` |
| --- | --- |
| 2 | `cli.py`, `__main__.py`, `commands/{gate,init,review,run,triage}.py` |
| 1 | `checks/{ai_policy,diff,hygiene,import_boundary,engine}.py`, `verify.py`, `agent_runner.py`, `formatting.py`, `intake/{brief,github,sanitize}.py`, `pipeline/{guards,handoff,hydrate,repro_verify,review_context,runner,state,usage}.py` |
| 0 | `__init__.py`, `models.py`, `git_ops.py`, `config.py`, `prompts.py` |

- No circular imports and no upward imports.
- No internal imports inside function bodies.
- No third-party runtime dependencies.
- Every module under `src/no_slop_pr/` must classify as `prod`.

## Packaging

These directories are the only source for packaged data:

- `skills/no-slop-pr/` ships as `no_slop_pr._skill_data`.
- `hooks/pre-push.example` ships as `no_slop_pr._hook_data`.

Do not copy their contents into Python fallback strings.

## Invariants

- Commits, diffs, and drafts contain no AI trailers or attributions.
- Nothing committed or generated contains secrets or local home paths.
- `triage` and `review` are read-only. `git status` snapshots before and after each call enforce this.
- Policy config is read from the base branch (`<base>:.no-slop-pr.yml`), so a branch cannot relax its own rules.
- Checkpoints, worktrees, and receipts stay outside the repository.
- `no-slop-pr run` never pushes.

## Flags and Config

- CLI flags are defined in `src/no_slop_pr/cli.py`. Config keys and defaults are in `src/no_slop_pr/config.py`.
- The `run:` section has exactly 9 keys: `issue_policy`, `max_rounds`, `protected_paths`, `setup_cmd`,
  `hydrate_max_bytes`, `max_tokens`, `max_cost_usd`, `review_lane`, `coder_retry_model`.
- `--angle-b-agent`, `--angle-b-cmd`, `--angle-b-model`, `--coder-retry-agent`, and `--coder-retry-cmd` are CLI-only.
- `oss-pr` line budgets: `L1` allows 35 net / 65 added prod lines, and `L2` allows 70 net / 110 added.
  A tier never weakens a stricter repository cap. Default line caps are advisory (`budget.enforce: warn`); explicit caps block per key unless `budget.enforce: warn` is explicit, or set `budget.enforce: block`.
- Top-level sections added in `v0.5.0`: `ai_policy:` (default `trailer: notice`) and `repro_verify:` (opt-in via `--verify-repro`; `review` also requires `--allow-untrusted-exec`).
- Top-level section added in `v0.5.1`: optional 3-level `boundaries.<rule-id>:` (delta-only `CHK-IMPORT-BOUNDARY`; disabled when absent/empty). Three advisory semantic review dimensions (`REV-MECHANISM`, `REV-LAYER`, `REV-ROOT-CAUSE`) run in `review` without ever altering `verdict`, `passed`, or exit codes.

## Where to Look

- Review lane routing: `resolve_review_lane` in `src/no_slop_pr/pipeline/guards.py`
- Pre-hydration limits and file skips: `src/no_slop_pr/pipeline/hydrate.py`
- Stage handoff format and size cap: `src/no_slop_pr/pipeline/handoff.py`
- Token and cost ledger: `src/no_slop_pr/pipeline/usage.py`
