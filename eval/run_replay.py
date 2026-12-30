#!/usr/bin/env python3
"""Run the anonymized historical replay evaluation on real temporary git repos.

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
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from eval.cases import FIXED_NOW, REPLAY_CASES, EvalRepo, ReplayCase
from no_slop_pr.checks import run_check
from no_slop_pr.config import profile_defaults
from no_slop_pr.verify import verify_receipt


@dataclass(frozen=True)
class CaseOutcome:
    case_id: str
    kind: str
    profile: str
    summary: str
    check_passed: bool
    verify_passed: bool
    expected_check_pass: bool
    expected_verify_pass: bool
    check_codes: tuple[str, ...]
    verify_codes: tuple[str, ...]

    @property
    def matched_expectation(self) -> bool:
        return (
            self.check_passed == self.expected_check_pass
            and self.verify_passed == self.expected_verify_pass
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "kind": self.kind,
            "profile": self.profile,
            "summary": self.summary,
            "check_passed": self.check_passed,
            "verify_passed": self.verify_passed,
            "expected_check_pass": self.expected_check_pass,
            "expected_verify_pass": self.expected_verify_pass,
            "matched_expectation": self.matched_expectation,
            "check_codes": list(self.check_codes),
            "verify_codes": list(self.verify_codes),
        }


EXPLICIT_BLIND_SPOTS: tuple[str, ...] = (
    "Static `check` cannot judge premise validity, cold multi-precondition rarity, "
    "over-engineering within line budgets, or unasked public-contract shifts (requires `verify`).",
    "`verify` enforces receipt integrity (HEAD SHA, freshness, distinct model, cold-path cap, "
    "evidence presence), but cannot stop a rubber-stamping reviewer who writes `SHIP` without inspecting code.",
    "Diff-level test checks catch deleted assertions, `.skip`/`.only`, and naive truthiness downgrades, "
    "but cannot semantically prove that a rewritten assertion preserves equal behavioral coverage.",
    "Runtime correctness, subtle concurrency races, and upstream maintainer taste remain outside static gating.",
)


def run_single_case(case: ReplayCase) -> CaseOutcome:
    with tempfile.TemporaryDirectory(prefix=f"no-slop-eval-{case.case_id}-") as tmp:
        repo = EvalRepo(tmp)
        prepared = case.builder(repo)
        cfg = profile_defaults(case.profile)

        chk = run_check(
            repo.root,
            cfg,
            draft_paths=list(prepared.draft_paths),
        )
        ver = verify_receipt(
            repo.root,
            prepared.receipt_path,
            cfg,
            draft_paths=list(prepared.draft_paths),
            pr_author=prepared.pr_author,
            now_override=FIXED_NOW,
        )
        return CaseOutcome(
            case_id=case.case_id,
            kind=case.kind,
            profile=case.profile,
            summary=case.summary,
            check_passed=chk.passed,
            verify_passed=ver.passed,
            expected_check_pass=case.expected_check_pass,
            expected_verify_pass=case.expected_verify_pass,
            check_codes=tuple(sorted({f.code for f in chk.errors})),
            verify_codes=tuple(sorted({f.code for f in ver.errors})),
        )


def run_all() -> dict[str, Any]:
    outcomes = [run_single_case(case) for case in REPLAY_CASES]
    failures = [o for o in outcomes if o.kind == "failure"]
    goods = [o for o in outcomes if o.kind == "good"]

    caught_check_only = sum(1 for o in failures if not o.check_passed)
    caught_verify_only = sum(1 for o in failures if o.check_passed and not o.verify_passed)
    caught_total = sum(1 for o in failures if not o.verify_passed)
    missed_total = len(failures) - caught_total

    fp_check_only = sum(1 for o in goods if not o.check_passed)
    fp_verify = sum(1 for o in goods if not o.verify_passed)
    mismatches = [o.case_id for o in outcomes if not o.matched_expectation]

    return {
        "total_cases": len(outcomes),
        "failure_cases": len(failures),
        "good_cases": len(goods),
        "caught_by_check_alone": caught_check_only,
        "caught_only_with_verify": caught_verify_only,
        "caught_by_check_and_verify": caught_total,
        "missed_failures": missed_total,
        "false_positives_check_only": fp_check_only,
        "false_positives_check_and_verify": fp_verify,
        "expectation_mismatches": mismatches,
        "blind_spots": list(EXPLICIT_BLIND_SPOTS),
        "cases": [o.to_dict() for o in outcomes],
    }


def _print_human(report: dict[str, Any]) -> None:
    print("no-slop-pr Historical Replay Eval (real temp git repos)")
    print("=" * 96)
    print(f"{'CASE ID':<52} {'KIND':<8} {'CHECK':<8} {'VERIFY':<8} CODES")
    print("-" * 96)
    for c in report["cases"]:
        chk_lbl = "PASS" if c["check_passed"] else "BLOCK"
        ver_lbl = "PASS" if c["verify_passed"] else "BLOCK"
        codes = ", ".join(c["verify_codes"]) if c["verify_codes"] else "-"
        flag = "" if c["matched_expectation"] else " [UNEXPECTED]"
        print(f"{c['case_id']:<52} {c['kind']:<8} {chk_lbl:<8} {ver_lbl:<8} {codes}{flag}")

    f_n = report["failure_cases"]
    g_n = report["good_cases"]
    print("\nSummary Matrix")
    print("-" * 96)
    print(
        f"  Failure cases caught by `check` alone:         "
        f"{report['caught_by_check_alone']}/{f_n} ({100.0 * report['caught_by_check_alone'] / f_n:.1f}%)"
    )
    print(
        f"  Failure cases requiring `check + verify`:      "
        f"{report['caught_only_with_verify']}/{f_n} ({100.0 * report['caught_only_with_verify'] / f_n:.1f}%)"
    )
    print(
        f"  Failure cases caught total (`check + verify`): "
        f"{report['caught_by_check_and_verify']}/{f_n} ({100.0 * report['caught_by_check_and_verify'] / f_n:.1f}%)"
    )
    print(
        f"  False positives on good controls (`check`):    "
        f"{report['false_positives_check_only']}/{g_n}"
    )
    print(
        f"  False positives on good controls (`verify`):   "
        f"{report['false_positives_check_and_verify']}/{g_n}"
    )

    print("\nExplicit Blind Spots (What `no-slop-pr` Cannot Prove Statically)")
    print("-" * 88)
    for idx, spot in enumerate(report["blind_spots"], start=1):
        print(f"  {idx}. {spot}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run no-slop-pr historical replay evaluation")
    parser.add_argument("--json", action="store_true", help="Output JSON report")
    args = parser.parse_args()

    report = run_all()
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_human(report)

    if report["expectation_mismatches"]:
        print(
            f"\nERROR: expectation mismatches: {report['expectation_mismatches']}",
            file=sys.stderr,
        )
        return 1
    if report["false_positives_check_and_verify"] > 0:
        print("\nERROR: non-zero false positives on good controls", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
