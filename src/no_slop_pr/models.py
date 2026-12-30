"""Shared domain models, result types, and error primitives (Layer 0)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

TRUST_NOTE = "External CLI output is self-declared by the reviewer model, not cryptographically attested."


class AgentError(RuntimeError):
    """Raised when an external agent CLI command cannot produce a trustworthy verdict (exit 2)."""


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str
    message: str
    file: str | None = None
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"code": self.code, "severity": self.severity, "message": self.message}
        if self.file is not None:
            d["file"] = self.file
        if self.line is not None:
            d["line"] = self.line
        return d


def err(findings: list[Finding], code: str, message: str, file: str | None = None, line: int | None = None) -> None:
    findings.append(Finding(code, "error", message, file, line))


def warn(findings: list[Finding], code: str, message: str, file: str | None = None, line: int | None = None) -> None:
    findings.append(Finding(code, "warning", message, file, line))


@dataclass
class DiffMetrics:
    prod_files: list[str] = field(default_factory=list)
    test_files: list[str] = field(default_factory=list)
    doc_files: list[str] = field(default_factory=list)
    binary_files: list[str] = field(default_factory=list)
    prod_added: int = 0
    prod_deleted: int = 0
    test_added: int = 0
    test_deleted: int = 0
    doc_added: int = 0
    doc_deleted: int = 0

    @property
    def prod_net(self) -> int:
        return self.prod_added - self.prod_deleted

    @property
    def test_net(self) -> int:
        return self.test_added - self.test_deleted

    def to_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        return {**{k: len(v) if isinstance(v, list) else v for k, v in raw.items()}, "prod_net": self.prod_net, "test_net": self.test_net}


@dataclass
class GateResult:
    profile: str
    branch: str
    head_sha: str
    findings: list[Finding] = field(default_factory=list)

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "error"]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "warning"]

    @property
    def passed(self) -> bool:
        return not self.errors

    def _base_dict(self) -> dict[str, Any]:
        return {
            "verdict": "PASS" if self.passed else "FAIL",
            "profile": self.profile,
            "branch": self.branch,
            "head_sha": self.head_sha,
            "error_count": len(self.errors),
            "warning_count": len(self.warnings),
            "findings": [f.to_dict() for f in self.findings],
        }


@dataclass
class CheckResult(GateResult):
    base_ref: str = ""
    metrics: DiffMetrics = field(default_factory=DiffMetrics)
    draft_files_checked: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            **self._base_dict(),
            "base_ref": self.base_ref,
            "metrics": self.metrics.to_dict(),
            "draft_files_checked": self.draft_files_checked,
        }


@dataclass
class VerifyResult(GateResult):
    receipt_path: str = ""
    check_result: CheckResult | None = None
    verdict_in_receipt: str | None = None
    author_model: str | None = None
    reviewer_model: str | None = None
    niche_preconditions_count: int | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            **self._base_dict(),
            "receipt_path": self.receipt_path,
            "receipt_verdict": self.verdict_in_receipt,
            "author_model": self.author_model,
            "reviewer_model": self.reviewer_model,
            "niche_preconditions_count": self.niche_preconditions_count,
        }
        if self.check_result is not None:
            payload["check"] = self.check_result.to_dict()
        return payload
