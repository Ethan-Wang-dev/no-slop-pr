#!/usr/bin/env python3
"""Run synthetic static rule regressions, receipt checks, clean controls, known misses, and v0.5.0 evidence cases.

Each case asserts exact expected error/warning/notice codes against real temporary git repos.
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
import re
import subprocess
import sys
import tempfile
from typing import Any

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC_DIR = os.path.join(REPO_ROOT, "src")
for p in (SRC_DIR, REPO_ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

from eval.cases import EVIDENCE_CASES, EVAL_CASES, FIXED_NOW, EvalCase, EvalRepo, EvidenceCase
from no_slop_pr.checks import run_check
from no_slop_pr.config import load_config
from no_slop_pr.git_ops import detect_base_ref
from no_slop_pr.verify import verify_receipt

_LINE_BUDGET_CODES = frozenset({
    "PROD_NET_BUDGET_EXCEEDED",
    "PROD_ADDED_BUDGET_EXCEEDED",
    "TEST_NET_BUDGET_EXCEEDED",
    "TEST_ADDED_BUDGET_EXCEEDED",
})


@dataclass(frozen=True)
class CaseResult:
    case_id: str
    suite: str
    summary: str
    actual_errors: tuple[str, ...]
    actual_warnings: tuple[str, ...]
    expected_errors: tuple[str, ...]
    expected_warnings: tuple[str, ...]
    actual_notices: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()

    @property
    def matched(self) -> bool:
        if self.suite == "evidence":
            return not self.problems
        return (
            set(self.actual_errors) == set(self.expected_errors)
            and set(self.actual_warnings) == set(self.expected_warnings)
        )

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "case_id": self.case_id,
            "suite": self.suite,
            "summary": self.summary,
            "matched": self.matched,
            "actual_errors": list(self.actual_errors),
            "expected_errors": list(self.expected_errors),
            "actual_warnings": list(self.actual_warnings),
            "expected_warnings": list(self.expected_warnings),
        }
        if self.actual_notices:
            data["actual_notices"] = list(self.actual_notices)
        if self.problems:
            data["problems"] = list(self.problems)
        return data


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


def _run_check_cli(repo_root: str, args: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["PYTHONPATH"] = os.pathsep.join(p for p in (SRC_DIR, env.get("PYTHONPATH", "")) if p)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "no_slop_pr", "check", "--repo", repo_root, "--base", "main", *args],
        cwd=os.path.dirname(repo_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )


def run_evidence_case(case: EvidenceCase) -> CaseResult:
    with tempfile.TemporaryDirectory(prefix=f"no-slop-eval-{case.case_id}-") as tmp:
        repo = EvalRepo(tmp)
        args = case.builder(repo)
        proc = _run_check_cli(repo.root, (*args, "--json"))
        human = _run_check_cli(repo.root, args) if case.forbidden_pattern else None

    problems: list[str] = []
    if proc.returncode != case.expected_exit:
        problems.append(f"exit {proc.returncode}, expected {case.expected_exit}")
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        problems.append(f"stdout is not JSON; stderr: {proc.stderr.strip()}")
        return CaseResult(
            case_id=case.case_id,
            suite=case.suite,
            summary=case.summary,
            actual_errors=(),
            actual_warnings=(),
            expected_errors=tuple(sorted(case.expected_errors)),
            expected_warnings=tuple(sorted(case.expected_warnings)),
            problems=tuple(problems),
        )

    findings = payload.get("findings", [])
    errors = tuple(sorted({f["code"] for f in findings if f["severity"] == "error"}))
    warnings = tuple(sorted({f["code"] for f in findings if f["severity"] == "warning"}))
    notice_items = [f for f in findings if f["severity"] == "notice"]
    notices = tuple(sorted({f["code"] for f in notice_items}))

    if set(errors) != set(case.expected_errors):
        problems.append(f"errors {list(errors)}, expected {sorted(case.expected_errors)}")
    if case.budget_warnings_only:
        non_budget = [c for c in warnings if c not in _LINE_BUDGET_CODES]
        if not warnings or non_budget:
            problems.append(f"warnings {list(warnings)}, expected line-budget warnings only")
    elif set(warnings) != set(case.expected_warnings):
        problems.append(f"warnings {list(warnings)}, expected {sorted(case.expected_warnings)}")

    missing_notices = set(case.required_notices) - set(notices)
    if missing_notices:
        problems.append(f"missing notices {sorted(missing_notices)}")
    if case.required_text is not None and not any(
        case.required_text in f["message"].lower() for f in notice_items
    ):
        problems.append(f"no notice contains {case.required_text!r}")

    status = (payload.get("repro_verify") or {}).get("status")
    if status != case.repro_status:
        problems.append(f"repro_verify.status={status!r}, expected {case.repro_status!r}")

    if case.boundaries_absent and "boundaries" in payload:
        problems.append("expected 'boundaries' key to be omitted when unconfigured")

    if human is not None and case.forbidden_pattern is not None:
        combined = "\n".join((proc.stdout, proc.stderr, human.stdout, human.stderr))
        hit = re.search(case.forbidden_pattern, combined, re.IGNORECASE)
        if hit:
            problems.append(f"forbidden wording matched: {hit.group(0)!r}")

    return CaseResult(
        case_id=case.case_id,
        suite=case.suite,
        summary=case.summary,
        actual_errors=errors,
        actual_warnings=warnings,
        expected_errors=tuple(sorted(case.expected_errors)),
        expected_warnings=tuple(sorted(case.expected_warnings)),
        actual_notices=notices,
        problems=tuple(problems),
    )


def run_all() -> dict[str, Any]:
    results = [run_case(c) for c in EVAL_CASES] + [run_evidence_case(c) for c in EVIDENCE_CASES]
    by_suite: dict[str, list[CaseResult]] = {s: [] for s in ("static", "receipt", "clean", "known_miss", "evidence")}
    for r in results:
        by_suite[r.suite].append(r)

    return {
        "total_cases": len(results),
        "total_matched": sum(1 for r in results if r.matched),
        "suites": {
            s: {"total": len(items), "matched": sum(1 for x in items if x.matched)}
            for s, items in by_suite.items()
        },
        "clean_false_positives": sum(1 for x in by_suite["clean"] if x.actual_errors),
        "mismatches": [r.case_id for r in results if not r.matched],
        "cases": [r.to_dict() for r in results],
    }


def _print_human(report: dict[str, Any]) -> None:
    print("no-slop-pr Synthetic Regression, Receipt, Known-Miss & Evidence Suite (real temp git repos)")
    print("=" * 102)
    print(f"{'CASE ID':<42} {'SUITE':<11} {'STATUS':<7} ACTUAL CODES")
    print("-" * 102)
    for c in report["cases"]:
        status = "OK" if c["matched"] else "FAIL"
        codes = (
            list(c["actual_errors"])
            + [f"WARN:{w}" for w in c["actual_warnings"]]
            + [f"NOTICE:{n}" for n in c.get("actual_notices", [])]
        )
        label = ", ".join(codes) if codes else "PASS (0 errors)"
        print(f"{c['case_id']:<42} {c['suite']:<11} {status:<7} {label}")
        for problem in c.get("problems", []):
            print(f"    MISMATCH: {problem}")

    s = report["suites"]
    print("\nSuite Summary (exact error, warning & evidence contract assertions)")
    print("-" * 102)
    print(f"  Static rule regressions (synthetic):  {s['static']['matched']}/{s['static']['total']} exact matches")
    print(f"  Receipt checker policy suite:         {s['receipt']['matched']}/{s['receipt']['total']} exact matches")
    print(f"  Clean control fixtures:               {s['clean']['matched']}/{s['clean']['total']} exact matches ({report['clean_false_positives']} false positives)")
    print(f"  Explicit known misses (expected PASS): {s['known_miss']['matched']}/{s['known_miss']['total']} documented blind spots")
    print(f"  v0.5.x evidence/repro/boundary:       {s['evidence']['matched']}/{s['evidence']['total']} exact matches")
    print(f"  Total:                                {report['total_matched']}/{report['total_cases']} exact matches")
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
