"""Shared domain models, result types, and error primitives (Layer 0)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

TRUST_NOTE = "External CLI output is self-declared by the reviewer model, not cryptographically attested."


class AgentError(RuntimeError):
    """Raised when an external agent CLI command cannot produce a trustworthy verdict (exit 2)."""


class IntakeError(ValueError):
    """Raised when a TaskBrief or GitHub issue cannot be loaded or validated (exit 2)."""


class PipelineError(RuntimeError):
    """Raised when the `no-slop-pr run` blueprint pipeline hits a configuration or state error (exit 2)."""


VALID_BRIEF_SOURCES = ("brief", "github_issue")
VALID_TRUST_LEVELS = ("trusted", "untrusted")
VALID_RUN_PHASES = (
    "init",
    "triaged",
    "isolated",
    "reproduced",
    "fixing",
    "verified",
    "completed",
    "dropped",
    "failed",
    "escalated",
)
TERMINAL_RUN_PHASES = frozenset({"completed", "dropped", "failed", "escalated"})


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


def _req_str(data: dict[str, Any], key: str, ctx: str, *, allow_empty: bool = False) -> str:
    val = data.get(key)
    if not isinstance(val, str) or (not allow_empty and not val.strip()):
        raise ValueError(f"{ctx}: field {key!r} must be a {'non-empty ' if not allow_empty else ''}string")
    return val


def _opt_str(data: dict[str, Any], key: str, ctx: str) -> str | None:
    val = data.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError(f"{ctx}: field {key!r} must be a string or null")
    return val


def _opt_int(data: dict[str, Any], key: str, ctx: str) -> int | None:
    val = data.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{ctx}: field {key!r} must be an integer or null")
    return val


def _str_list(data: dict[str, Any], key: str, ctx: str) -> list[str]:
    val = data.get(key, [])
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise ValueError(f"{ctx}: field {key!r} must be a list of strings")
    return list(val)


@dataclass
class TaskBrief:
    source: str
    trust: str
    title: str
    body: str
    issue_url: str | None = None
    issue_author: str | None = None
    repro_hint: str | None = None
    test_cmd: str | None = None
    repro_cmd: str | None = None
    constraints: list[str] = field(default_factory=list)
    raw_metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.source not in VALID_BRIEF_SOURCES:
            raise ValueError(f"TaskBrief.source must be one of {VALID_BRIEF_SOURCES}, got {self.source!r}")
        if self.trust not in VALID_TRUST_LEVELS:
            raise ValueError(f"TaskBrief.trust must be one of {VALID_TRUST_LEVELS}, got {self.trust!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "trust": self.trust,
            "title": self.title,
            "body": self.body,
            "issue_url": self.issue_url,
            "issue_author": self.issue_author,
            "repro_hint": self.repro_hint,
            "test_cmd": self.test_cmd,
            "repro_cmd": self.repro_cmd,
            "constraints": list(self.constraints),
            "raw_metadata": dict(self.raw_metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TaskBrief:
        if not isinstance(data, dict):
            raise ValueError("TaskBrief JSON must be an object")
        meta = data.get("raw_metadata", {})
        if not isinstance(meta, dict):
            raise ValueError("TaskBrief: field 'raw_metadata' must be an object")
        return cls(
            source=_req_str(data, "source", "TaskBrief"),
            trust=_req_str(data, "trust", "TaskBrief"),
            title=_req_str(data, "title", "TaskBrief"),
            body=_req_str(data, "body", "TaskBrief"),
            issue_url=_opt_str(data, "issue_url", "TaskBrief"),
            issue_author=_opt_str(data, "issue_author", "TaskBrief"),
            repro_hint=_opt_str(data, "repro_hint", "TaskBrief"),
            test_cmd=_opt_str(data, "test_cmd", "TaskBrief"),
            repro_cmd=_opt_str(data, "repro_cmd", "TaskBrief"),
            constraints=_str_list(data, "constraints", "TaskBrief"),
            raw_metadata=dict(meta),
        )


@dataclass
class AttemptRecord:
    round_num: int
    repro_exit_code: int | None = None
    test_exit_code: int | None = None
    check_verdict: str | None = None
    review_verdict: str | None = None
    blocking_reasons: list[str] = field(default_factory=list)
    head_sha: str | None = None
    coder_summary: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "round_num": self.round_num,
            "repro_exit_code": self.repro_exit_code,
            "test_exit_code": self.test_exit_code,
            "check_verdict": self.check_verdict,
            "review_verdict": self.review_verdict,
            "blocking_reasons": list(self.blocking_reasons),
            "head_sha": self.head_sha,
        }
        if self.coder_summary is not None:
            d["coder_summary"] = self.coder_summary
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AttemptRecord:
        if not isinstance(data, dict):
            raise ValueError("AttemptRecord JSON must be an object")
        rn = data.get("round_num")
        if isinstance(rn, bool) or not isinstance(rn, int) or rn < 1:
            raise ValueError("AttemptRecord: field 'round_num' must be a positive integer")
        return cls(
            round_num=rn,
            repro_exit_code=_opt_int(data, "repro_exit_code", "AttemptRecord"),
            test_exit_code=_opt_int(data, "test_exit_code", "AttemptRecord"),
            check_verdict=_opt_str(data, "check_verdict", "AttemptRecord"),
            review_verdict=_opt_str(data, "review_verdict", "AttemptRecord"),
            blocking_reasons=_str_list(data, "blocking_reasons", "AttemptRecord"),
            head_sha=_opt_str(data, "head_sha", "AttemptRecord"),
            coder_summary=_opt_str(data, "coder_summary", "AttemptRecord"),
        )


@dataclass
class RunState:
    run_id: str
    repo_root: str
    base_ref: str
    base_sha: str
    brief: TaskBrief
    schema_version: int = 1
    worktree_path: str | None = None
    branch_name: str | None = None
    phase: str = "init"
    triage_receipt_path: str | None = None
    repro_command: str | None = None
    repro_files: dict[str, str] = field(default_factory=dict)
    repro_red_exit_code: int | None = None
    repro_red_output_tail: str = ""
    attempts: list[AttemptRecord] = field(default_factory=list)
    review_receipt_path: str | None = None
    pr_draft_path: str | None = None
    stop_reason: str | None = None
    coder_summary: str | None = None
    run_options: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ValueError(f"Unsupported RunState schema_version: {self.schema_version!r}")
        if self.phase not in VALID_RUN_PHASES:
            raise ValueError(f"RunState.phase must be one of {VALID_RUN_PHASES}, got {self.phase!r}")

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "repo_root": self.repo_root,
            "base_ref": self.base_ref,
            "base_sha": self.base_sha,
            "worktree_path": self.worktree_path,
            "branch_name": self.branch_name,
            "phase": self.phase,
            "brief": self.brief.to_dict(),
            "triage_receipt_path": self.triage_receipt_path,
            "repro_command": self.repro_command,
            "repro_files": dict(self.repro_files),
            "repro_red_exit_code": self.repro_red_exit_code,
            "repro_red_output_tail": self.repro_red_output_tail,
            "attempts": [a.to_dict() for a in self.attempts],
            "review_receipt_path": self.review_receipt_path,
            "pr_draft_path": self.pr_draft_path,
            "stop_reason": self.stop_reason,
            "run_options": dict(self.run_options),
        }
        if self.coder_summary is not None:
            d["coder_summary"] = self.coder_summary
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RunState:
        if not isinstance(data, dict):
            raise ValueError("RunState JSON must be an object")
        sv = data.get("schema_version")
        if isinstance(sv, bool) or sv != 1:
            raise ValueError(f"Unsupported RunState schema_version: {sv!r}")
        raw_brief = data.get("brief")
        if not isinstance(raw_brief, dict):
            raise ValueError("RunState: field 'brief' must be an object")
        raw_repro_files = data.get("repro_files", {})
        if not isinstance(raw_repro_files, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw_repro_files.items()
        ):
            raise ValueError("RunState: field 'repro_files' must be a string-to-string mapping")
        raw_attempts = data.get("attempts", [])
        if not isinstance(raw_attempts, list):
            raise ValueError("RunState: field 'attempts' must be a list")
        raw_opts = data.get("run_options", {})
        if not isinstance(raw_opts, dict):
            raise ValueError("RunState: field 'run_options' must be an object")
        for opt_str_key in (
            "config_path",
            "config_sha256",
            "coder_agent",
            "coder_cmd",
            "coder_model",
            "reviewer_agent",
            "reviewer_cmd",
            "reviewer_model",
            "triage_agent",
            "triage_cmd",
            "triage_model",
            "setup_cmd",
            "complexity_tier",
        ):
            if opt_str_key in raw_opts:
                _opt_str(raw_opts, opt_str_key, "RunState.run_options")
        if "no_config" in raw_opts and raw_opts["no_config"] is not None and not isinstance(raw_opts["no_config"], bool):
            raise ValueError("RunState.run_options: field 'no_config' must be a boolean or null")
        return cls(
            schema_version=sv,
            run_id=_req_str(data, "run_id", "RunState"),
            repo_root=_req_str(data, "repo_root", "RunState"),
            base_ref=_req_str(data, "base_ref", "RunState"),
            base_sha=_req_str(data, "base_sha", "RunState"),
            worktree_path=_opt_str(data, "worktree_path", "RunState"),
            branch_name=_opt_str(data, "branch_name", "RunState"),
            phase=_req_str(data, "phase", "RunState"),
            brief=TaskBrief.from_dict(raw_brief),
            triage_receipt_path=_opt_str(data, "triage_receipt_path", "RunState"),
            repro_command=_opt_str(data, "repro_command", "RunState"),
            repro_files=dict(raw_repro_files),
            repro_red_exit_code=_opt_int(data, "repro_red_exit_code", "RunState"),
            repro_red_output_tail=_req_str(data, "repro_red_output_tail", "RunState", allow_empty=True),
            attempts=[AttemptRecord.from_dict(a) for a in raw_attempts],
            review_receipt_path=_opt_str(data, "review_receipt_path", "RunState"),
            pr_draft_path=_opt_str(data, "pr_draft_path", "RunState"),
            stop_reason=_opt_str(data, "stop_reason", "RunState"),
            coder_summary=_opt_str(data, "coder_summary", "RunState"),
            run_options=dict(raw_opts),
        )
