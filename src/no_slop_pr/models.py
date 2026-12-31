"""Shared domain models, result types, and error primitives (Layer 0)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
from typing import Any

TRUST_NOTE = "External CLI output is self-declared by the reviewer model, not cryptographically attested."


class AgentError(RuntimeError):
    """Raised when an external agent CLI command cannot produce a trustworthy verdict (exit 2)."""

    def __init__(
        self,
        message: str,
        *,
        usage: Any = None,
        stdout: str = "",
        stderr: str = "",
        duration_s: float = 0.0,
    ) -> None:
        super().__init__(message)
        self.usage = usage
        self.stdout = stdout
        self.stderr = stderr
        self.duration_s = duration_s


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
RESUMABLE_CHECKPOINT_PHASES = frozenset({"init", "triaged", "isolated", "reproduced", "fixing", "verified"})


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


def notice(findings: list[Finding], code: str, message: str, file: str | None = None, line: int | None = None) -> None:
    findings.append(Finding(code, "notice", message, file, line))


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


@dataclass(frozen=True)
class LineStat:
    files: int = 0
    added: int = 0
    deleted: int = 0
    net: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "files": self.files,
            "added": self.added,
            "deleted": self.deleted,
            "net": self.net,
        }


@dataclass(frozen=True)
class BudgetReport:
    prod: LineStat
    test: LineStat
    generated: LineStat
    pure_renames: int = 0
    exempt_reason: str | None = None
    exempt_applied: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "prod": self.prod.to_dict(),
            "test": self.test.to_dict(),
            "generated": self.generated.to_dict(),
            "pure_renames": self.pure_renames,
            "exempt_reason": self.exempt_reason,
            "exempt_applied": self.exempt_applied,
        }


@dataclass
class GateResult:
    profile: str
    branch: str
    head_sha: str
    findings: list[Finding] = field(default_factory=list)
    budget: dict[str, Any] | None = field(default=None, kw_only=True)
    ai_policy: dict[str, Any] | None = field(default=None, kw_only=True)
    repro_verify: dict[str, Any] | None = field(default=None, kw_only=True)
    boundaries: dict[str, Any] | None = field(default=None, kw_only=True)

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "error"]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "warning"]

    @property
    def notices(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "notice"]

    @property
    def passed(self) -> bool:
        return not self.errors

    def _base_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "verdict": "PASS" if self.passed else "FAIL",
            "profile": self.profile,
            "branch": self.branch,
            "head_sha": self.head_sha,
            "error_count": len(self.errors),
            "warning_count": len(self.warnings),
            "findings": [f.to_dict() for f in self.findings],
            "notice_count": len(self.notices),
            "notices": [f.to_dict() for f in self.notices],
            "budget": self.budget,
            "ai_policy": self.ai_policy,
            "repro_verify": self.repro_verify,
        }
        # Omitted, not null, so output is unchanged when no boundaries are configured.
        if self.boundaries is not None:
            d["boundaries"] = self.boundaries
        return d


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


def _opt_float(data: dict[str, Any], key: str, ctx: str) -> float | None:
    val = data.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)) or math.isnan(val) or math.isinf(val):
        raise ValueError(f"{ctx}: field {key!r} must be a finite number or null")
    return float(val)


def _req_nonneg_int(data: dict[str, Any], key: str, ctx: str, *, default: int = 0) -> int:
    val = data.get(key, default)
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ValueError(f"{ctx}: field {key!r} must be a non-negative integer")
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
    coder_model_used: str | None = None
    review_lane_used: str | None = None
    review_angle_b_verdict: str | None = None
    review_angle_b_score: int | None = None
    review_angle_b_receipt_path: str | None = None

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
        if self.coder_model_used is not None:
            d["coder_model_used"] = self.coder_model_used
        if self.review_lane_used is not None:
            d["review_lane_used"] = self.review_lane_used
        if self.review_angle_b_verdict is not None:
            d["review_angle_b_verdict"] = self.review_angle_b_verdict
        if self.review_angle_b_score is not None:
            d["review_angle_b_score"] = self.review_angle_b_score
        if self.review_angle_b_receipt_path is not None:
            d["review_angle_b_receipt_path"] = self.review_angle_b_receipt_path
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
            coder_model_used=_opt_str(data, "coder_model_used", "AttemptRecord"),
            review_lane_used=_opt_str(data, "review_lane_used", "AttemptRecord"),
            review_angle_b_verdict=_opt_str(data, "review_angle_b_verdict", "AttemptRecord"),
            review_angle_b_score=_opt_int(data, "review_angle_b_score", "AttemptRecord"),
            review_angle_b_receipt_path=_opt_str(data, "review_angle_b_receipt_path", "AttemptRecord"),
        )


@dataclass
class StageUsage:
    stage: str
    round_num: int = 0
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float | None = None
    duration_s: float = 0.0
    estimated: bool = False
    source: str = "estimated"

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "round_num": self.round_num,
            "model": self.model,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "total_tokens": self.total_tokens,
            "cost_usd": self.cost_usd,
            "duration_s": self.duration_s,
            "estimated": self.estimated,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StageUsage:
        if not isinstance(data, dict):
            raise ValueError("StageUsage JSON must be an object")
        est = data.get("estimated", False)
        if not isinstance(est, bool):
            raise ValueError("StageUsage: field 'estimated' must be a boolean")
        cost = _opt_float(data, "cost_usd", "StageUsage")
        if cost is not None and cost < 0:
            raise ValueError("StageUsage: field 'cost_usd' must be non-negative or null")
        dur = _opt_float(data, "duration_s", "StageUsage")
        if dur is None:
            dur = 0.0
        elif dur < 0:
            raise ValueError("StageUsage: field 'duration_s' must be non-negative")
        return cls(
            stage=_req_str(data, "stage", "StageUsage"),
            round_num=_req_nonneg_int(data, "round_num", "StageUsage", default=0),
            model=_req_str(data, "model", "StageUsage", allow_empty=True) if "model" in data else "",
            input_tokens=_req_nonneg_int(data, "input_tokens", "StageUsage", default=0),
            output_tokens=_req_nonneg_int(data, "output_tokens", "StageUsage", default=0),
            cache_write_tokens=_req_nonneg_int(data, "cache_write_tokens", "StageUsage", default=0),
            cache_read_tokens=_req_nonneg_int(data, "cache_read_tokens", "StageUsage", default=0),
            total_tokens=_req_nonneg_int(data, "total_tokens", "StageUsage", default=0),
            cost_usd=cost,
            duration_s=dur,
            estimated=est,
            source=_req_str(data, "source", "StageUsage") if "source" in data else "estimated",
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
    last_completed_phase: str | None = None
    triage_receipt_path: str | None = None
    repro_command: str | None = None
    repro_files: dict[str, str] = field(default_factory=dict)
    repro_red_exit_code: int | None = None
    repro_red_output_tail: str = ""
    attempts: list[AttemptRecord] = field(default_factory=list)
    review_receipt_path: str | None = None
    review_angle_b_receipt_path: str | None = None
    review_lane_used: str | None = None
    pr_draft_path: str | None = None
    stop_reason: str | None = None
    coder_summary: str | None = None
    hydration_stats: dict[str, Any] | None = None
    usage_ledger: list[StageUsage] = field(default_factory=list)
    run_options: dict[str, Any] = field(default_factory=dict)
    pending_round: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ValueError(f"Unsupported RunState schema_version: {self.schema_version!r}")
        if self.phase not in VALID_RUN_PHASES:
            raise ValueError(f"RunState.phase must be one of {VALID_RUN_PHASES}, got {self.phase!r}")
        if self.last_completed_phase is not None and self.last_completed_phase not in RESUMABLE_CHECKPOINT_PHASES:
            raise ValueError(
                f"RunState.last_completed_phase must be one of {sorted(RESUMABLE_CHECKPOINT_PHASES)} or null, "
                f"got {self.last_completed_phase!r}"
            )
        if self.review_lane_used is not None and self.review_lane_used not in ("fast", "dual"):
            raise ValueError(
                f"RunState.review_lane_used must be 'fast', 'dual', or null, got {self.review_lane_used!r}"
            )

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
            "last_completed_phase": self.last_completed_phase,
            "brief": self.brief.to_dict(),
            "triage_receipt_path": self.triage_receipt_path,
            "repro_command": self.repro_command,
            "repro_files": dict(self.repro_files),
            "repro_red_exit_code": self.repro_red_exit_code,
            "repro_red_output_tail": self.repro_red_output_tail,
            "attempts": [a.to_dict() for a in self.attempts],
            "review_receipt_path": self.review_receipt_path,
            "review_angle_b_receipt_path": self.review_angle_b_receipt_path,
            "review_lane_used": self.review_lane_used,
            "pr_draft_path": self.pr_draft_path,
            "stop_reason": self.stop_reason,
            "hydration_stats": dict(self.hydration_stats) if self.hydration_stats is not None else None,
            "usage_ledger": [u.to_dict() for u in self.usage_ledger],
            "run_options": dict(self.run_options),
            "pending_round": dict(self.pending_round) if self.pending_round is not None else None,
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
        raw_hydration = data.get("hydration_stats")
        if raw_hydration is not None and not isinstance(raw_hydration, dict):
            raise ValueError("RunState: field 'hydration_stats' must be an object or null")
        raw_usage = data.get("usage_ledger", [])
        if not isinstance(raw_usage, list):
            raise ValueError("RunState: field 'usage_ledger' must be a list")
        raw_opts = data.get("run_options", {})
        if not isinstance(raw_opts, dict):
            raise ValueError("RunState: field 'run_options' must be an object")
        raw_pending = data.get("pending_round")
        if raw_pending is not None and not isinstance(raw_pending, dict):
            raise ValueError("RunState: field 'pending_round' must be an object or null")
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
            "review_lane",
            "angle_b_agent",
            "angle_b_cmd",
            "angle_b_model",
            "coder_retry_agent",
            "coder_retry_cmd",
            "coder_retry_model",
        ):
            if opt_str_key in raw_opts:
                _opt_str(raw_opts, opt_str_key, "RunState.run_options")
        if "no_config" in raw_opts and raw_opts["no_config"] is not None and not isinstance(raw_opts["no_config"], bool):
            raise ValueError("RunState.run_options: field 'no_config' must be a boolean or null")
        if "hydrate_max_bytes" in raw_opts:
            hmb = _opt_int(raw_opts, "hydrate_max_bytes", "RunState.run_options")
            if hmb is not None and hmb < 0:
                raise ValueError("RunState.run_options: field 'hydrate_max_bytes' must be non-negative or null")
        if "max_tokens" in raw_opts:
            mt = _opt_int(raw_opts, "max_tokens", "RunState.run_options")
            if mt is not None and mt <= 0:
                raise ValueError("RunState.run_options: field 'max_tokens' must be positive or null")
        if "max_cost_usd" in raw_opts:
            mc = _opt_float(raw_opts, "max_cost_usd", "RunState.run_options")
            if mc is not None and mc <= 0:
                raise ValueError("RunState.run_options: field 'max_cost_usd' must be positive or null")
        return cls(
            schema_version=sv,
            run_id=_req_str(data, "run_id", "RunState"),
            repo_root=_req_str(data, "repo_root", "RunState"),
            base_ref=_req_str(data, "base_ref", "RunState"),
            base_sha=_req_str(data, "base_sha", "RunState"),
            worktree_path=_opt_str(data, "worktree_path", "RunState"),
            branch_name=_opt_str(data, "branch_name", "RunState"),
            phase=_req_str(data, "phase", "RunState"),
            last_completed_phase=_opt_str(data, "last_completed_phase", "RunState"),
            brief=TaskBrief.from_dict(raw_brief),
            triage_receipt_path=_opt_str(data, "triage_receipt_path", "RunState"),
            repro_command=_opt_str(data, "repro_command", "RunState"),
            repro_files=dict(raw_repro_files),
            repro_red_exit_code=_opt_int(data, "repro_red_exit_code", "RunState"),
            repro_red_output_tail=_req_str(data, "repro_red_output_tail", "RunState", allow_empty=True),
            attempts=[AttemptRecord.from_dict(a) for a in raw_attempts],
            review_receipt_path=_opt_str(data, "review_receipt_path", "RunState"),
            review_angle_b_receipt_path=_opt_str(data, "review_angle_b_receipt_path", "RunState"),
            review_lane_used=_opt_str(data, "review_lane_used", "RunState"),
            pr_draft_path=_opt_str(data, "pr_draft_path", "RunState"),
            stop_reason=_opt_str(data, "stop_reason", "RunState"),
            coder_summary=_opt_str(data, "coder_summary", "RunState"),
            hydration_stats=dict(raw_hydration) if raw_hydration is not None else None,
            usage_ledger=[StageUsage.from_dict(u) for u in raw_usage],
            run_options=dict(raw_opts),
            pending_round=dict(raw_pending) if raw_pending is not None else None,
        )
