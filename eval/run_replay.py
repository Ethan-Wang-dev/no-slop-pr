#!/usr/bin/env python3
"""Run synthetic static rule regressions, receipt checks, clean controls, and known misses.

Each case asserts exact expected error and warning codes against real temporary git repos.
This is a synthetic regression & contract suite — not a real-world detection-rate benchmark.

Usage:
  python3 eval/run_replay.py
  python3 eval/run_replay.py --json
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
import sys
import tempfile
from typing import Any

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC_DIR = os.path.join(REPO_ROOT, "src")
for p in (SRC_DIR, REPO_ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

from eval.cases import EVAL_CASES, FIXED_NOW, EvalCase, EvalRepo
from no_slop_pr.checks import run_check
from no_slop_pr.config import load_config
from no_slop_pr.git_ops import detect_base_ref
from no_slop_pr.verify import verify_receipt


@dataclass(frozen=True)
class CaseResult:
    case_id: str
    suite: str
    summary: str
    actual_errors: tuple[str, ...]
    actual_warnings: tuple[str, ...]
    expected_errors: tuple[str, ...]
    expected_warnings: tuple[str, ...]

    @property
    def matched(self) -> bool:
        return (
            set(self.actual_errors) == set(self.expected_errors)
            and set(self.actual_warnings) == set(self.expected_warnings)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "suite": self.suite,
            "summary": self.summary,
            "matched": self.matched,
            "actual_errors": list(self.actual_errors),
            "expected_errors": list(self.expected_errors),
            "actual_warnings": list(self.actual_warnings),
            "expected_warnings": list(self.expected_warnings),
        }


def run_case(case: EvalCase) -> CaseResult:
    with tempfile.TemporaryDirectory(prefix=f"no-slop-eval-{case.case_id}-") as tmp:
        repo = EvalRepo(tmp)
        prep = case.builder(repo)
        base_ref = detect_base_ref(repo.root)
        cfg = load_config(repo.root, base_ref=base_ref, profile_override=case.profile)

        if case.suite in ("receipt", "clean") and prep.receipt_path:
            res = verify_receipt(
                repo.root,
                prep.receipt_path,
                cfg,
                base_ref=base_ref,
                draft_paths=list(prep.draft_paths),
                pr_author=prep.pr_author,
                now_override=FIXED_NOW,
            )
        else:
            res = run_check(repo.root, cfg, base_ref=base_ref, draft_paths=list(prep.draft_paths))

        return CaseResult(
            case_id=case.case_id,
            suite=case.suite,
            summary=case.summary,
            actual_errors=tuple(sorted({f.code for f in res.errors})),
            actual_warnings=tuple(sorted({f.code for f in res.warnings})),
            expected_errors=tuple(sorted(case.expected_errors)),
            expected_warnings=tuple(sorted(case.expected_warnings)),
        )


def run_all() -> dict[str, Any]:
    results = [run_case(c) for c in EVAL_CASES]
    by_suite: dict[str, list[CaseResult]] = {s: [] for s in ("static", "receipt", "clean", "known_miss")}
    for r in results:
        by_suite[r.suite].append(r)

    return {
        "total_cases": len(results),
        "suites": {
            s: {"total": len(items), "matched": sum(1 for x in items if x.matched)}
            for s, items in by_suite.items()
        },
        "clean_false_positives": sum(1 for x in by_suite["clean"] if x.actual_errors),
        "mismatches": [r.case_id for r in results if not r.matched],
        "cases": [r.to_dict() for r in results],
    }


def _print_human(report: dict[str, Any]) -> None:
    print("no-slop-pr Synthetic Regression, Receipt & Known-Miss Suite (real temp git repos)")
    print("=" * 98)
    print(f"{'CASE ID':<42} {'SUITE':<11} {'STATUS':<7} ACTUAL CODES")
    print("-" * 98)
    for c in report["cases"]:
        status = "OK" if c["matched"] else "FAIL"
        codes = list(c["actual_errors"]) + [f"WARN:{w}" for w in c["actual_warnings"]]
        label = ", ".join(codes) if codes else "PASS (0 errors)"
        print(f"{c['case_id']:<42} {c['suite']:<11} {status:<7} {label}")

    s = report["suites"]
    print("\nSuite Summary (exact error & warning code assertions)")
    print("-" * 98)
    print(f"  Static rule regressions (synthetic):  {s['static']['matched']}/{s['static']['total']} exact matches")
    print(f"  Receipt checker policy suite:         {s['receipt']['matched']}/{s['receipt']['total']} exact matches")
    print(f"  Clean control fixtures:               {s['clean']['matched']}/{s['clean']['total']} exact matches ({report['clean_false_positives']} false positives)")
    print(f"  Explicit known misses (expected PASS): {s['known_miss']['matched']}/{s['known_miss']['total']} documented blind spots")
    print("\nNote: Synthetic fixtures written alongside the rules verify regression & receipt contracts;")
    print("they are not an empirical detection-rate measurement on unseen external PRs.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run no-slop-pr synthetic eval & known-miss suite")
    parser.add_argument("--json", action="store_true", help="Output JSON report")
    args = parser.parse_args()

    report = run_all()
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_human(report)
    if report["mismatches"]:
        print(f"\nERROR: exact-code mismatches: {report['mismatches']}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
