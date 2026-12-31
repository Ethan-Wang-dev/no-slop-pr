"""Full-pipeline Token/Cost usage parser, ledger summary, Markdown table, and budget guard (Layer 1)."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import re
from typing import Any, Sequence

from no_slop_pr.models import StageUsage

_MAX_SCAN_TEXT_CHARS = 400_000
_MAX_JSON_LINES = 4_000
_FENCE_RE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)```", re.DOTALL | re.IGNORECASE)

# Boat summary regexes (supports both Chinese Boat receipt format and English summary variants)
_BOAT_ZH_TOTAL_RE = re.compile(r"总计\s*([\d,]+)\s*tokens?", re.IGNORECASE)
_BOAT_ZH_IN_RE = re.compile(r"输入\s*([\d,]+)")
_BOAT_ZH_OUT_RE = re.compile(r"输出\s*([\d,]+)")
_BOAT_ZH_CW_RE = re.compile(r"缓存写(?:入)?\s*([\d,]+)")
_BOAT_ZH_CR_RE = re.compile(r"缓存读(?:取)?\s*([\d,]+)")
_BOAT_EN_TOTAL_RE = re.compile(r"\btotal\s*[:=]?\s*([\d,]+)\s*tokens?\b", re.IGNORECASE)
_BOAT_EN_IN_RE = re.compile(r"\b(?:input|in)\s*[:=]?\s*([\d,]+)\b", re.IGNORECASE)
_BOAT_EN_OUT_RE = re.compile(r"\b(?:output|out)\s*[:=]?\s*([\d,]+)\b", re.IGNORECASE)
_BOAT_EN_CW_RE = re.compile(r"\bcache[_\s-]?write\s*[:=]?\s*([\d,]+)\b", re.IGNORECASE)
_BOAT_EN_CR_RE = re.compile(r"\bcache[_\s-]?read\s*[:=]?\s*([\d,]+)\b", re.IGNORECASE)
_BOAT_USAGE_JSON_PREFIX = "BOAT_CLAUDE_USAGE_JSON:"
_USD_RE = re.compile(r"(?:约\s*|~\s*)?\$\s*([0-9]+(?:\.[0-9]+)?)")


def _safe_nonneg_int(val: Any) -> int | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, int) and val >= 0:
        return val
    return None


def _safe_nonneg_float(val: Any) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        if not math.isnan(f) and not math.isinf(f) and f >= 0.0:
            return f
    return None


def _parse_int_commas(match: re.Match[str] | None) -> int | None:
    if match is None:
        return None
    try:
        val = int(match.group(1).replace(",", ""))
        return val if val >= 0 else None
    except ValueError:
        return None


def _bounded_text(text: str) -> str:
    if len(text) <= _MAX_SCAN_TEXT_CHARS:
        return text
    half = _MAX_SCAN_TEXT_CHARS // 2
    return text[:half] + "\n" + text[-half:]


def _collect_json_dicts(text: str) -> list[dict[str, Any]]:
    """Safely extract top-level JSON objects from whole text, JSONL lines, or fenced blocks without raising."""
    if not text or not text.strip():
        return []
    bounded = _bounded_text(text)
    objs: list[dict[str, Any]] = []

    stripped = bounded.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                objs.append(parsed)
                return objs
        except (json.JSONDecodeError, ValueError, RecursionError):
            pass

    lines_checked = 0
    for raw_line in bounded.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        lines_checked += 1
        if lines_checked > _MAX_JSON_LINES:
            break
        try:
            parsed = json.loads(line)
            if isinstance(parsed, dict):
                objs.append(parsed)
        except (json.JSONDecodeError, ValueError, RecursionError):
            continue

    if objs:
        return objs

    for fenced in _FENCE_RE.findall(bounded):
        cand = fenced.strip()
        if not cand.startswith("{"):
            continue
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                objs.append(parsed)
        except (json.JSONDecodeError, ValueError, RecursionError):
            continue
    return objs


def _extract_claude_cost(obj: dict[str, Any], usage: dict[str, Any]) -> float | None:
    for key in ("total_cost_usd", "cost_usd"):
        cost = _safe_nonneg_float(obj.get(key))
        if cost is not None:
            return cost
    cost = _safe_nonneg_float(usage.get("cost_usd"))
    if cost is not None:
        return cost
    model_usage = obj.get("modelUsage")
    if isinstance(model_usage, dict):
        costs = [
            c
            for item in model_usage.values()
            if isinstance(item, dict) and (c := _safe_nonneg_float(item.get("costUSD"))) is not None
        ]
        if costs:
            return round(sum(costs), 6)
    return None


def _try_parse_gemini(dicts: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    for d in dicts:
        stats = d.get("stats")
        if isinstance(stats, dict) and isinstance(stats.get("models"), dict):
            in_tok = out_tok = cr = total = 0
            matched_any = False
            for m_data in stats["models"].values():
                if not isinstance(m_data, dict):
                    continue
                toks = m_data.get("tokens")
                if not isinstance(toks, dict):
                    continue
                p = _safe_nonneg_int(toks.get("prompt"))
                if p is None:
                    p = _safe_nonneg_int(toks.get("input"))
                c = _safe_nonneg_int(toks.get("candidates"))
                if c is None:
                    c = _safe_nonneg_int(toks.get("output"))
                cached = _safe_nonneg_int(toks.get("cached")) or 0
                thoughts = _safe_nonneg_int(toks.get("thoughts")) or 0
                tot = _safe_nonneg_int(toks.get("total"))
                if p is None and c is None and tot is None:
                    continue
                matched_any = True
                p_val = p or 0
                c_val = c or 0
                in_tok += p_val
                out_tok += c_val
                cr += cached
                total += tot if tot is not None else (p_val + c_val + thoughts)
            if matched_any:
                cost = _safe_nonneg_float(d.get("total_cost_usd"))
                if cost is None:
                    cost = _safe_nonneg_float(d.get("cost_usd"))
                return {
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "cache_write_tokens": 0,
                    "cache_read_tokens": cr,
                    "total_tokens": total,
                    "cost_usd": cost,
                    "source": "gemini_json",
                }

        um = d.get("usageMetadata")
        if isinstance(um, dict):
            p = _safe_nonneg_int(um.get("promptTokenCount"))
            c = _safe_nonneg_int(um.get("candidatesTokenCount"))
            if p is not None and c is not None:
                cr = _safe_nonneg_int(um.get("cachedContentTokenCount")) or 0
                tot = _safe_nonneg_int(um.get("totalTokenCount"))
                return {
                    "input_tokens": p,
                    "output_tokens": c,
                    "cache_write_tokens": 0,
                    "cache_read_tokens": cr,
                    "total_tokens": tot if tot is not None else (p + c),
                    "cost_usd": _safe_nonneg_float(d.get("cost_usd")),
                    "source": "gemini_json",
                }
    return None


def _try_parse_claude_or_boat_json(dicts: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    for d in dicts:
        u = d.get("usage")
        if not isinstance(u, dict):
            continue
        is_codex_shape = "cached_input_tokens" in u or d.get("type") in ("turn.completed", "response.completed")
        if is_codex_shape:
            continue
        has_claude_markers = (
            "cache_creation_input_tokens" in u
            or "cache_read_input_tokens" in u
            or "total_cost_usd" in d
            or "cost_usd" in d
            or "cost_usd" in u
            or d.get("type") == "result"
        )
        if not has_claude_markers:
            continue
        in_tok = _safe_nonneg_int(u.get("input_tokens"))
        out_tok = _safe_nonneg_int(u.get("output_tokens"))
        if in_tok is None or out_tok is None:
            continue
        cw = _safe_nonneg_int(u.get("cache_creation_input_tokens")) or 0
        cr = _safe_nonneg_int(u.get("cache_read_input_tokens")) or 0
        comp_sum = in_tok + out_tok + cw + cr
        explicit_tot = _safe_nonneg_int(u.get("total_tokens"))
        total_tok = explicit_tot if (explicit_tot is not None and explicit_tot >= comp_sum) else comp_sum
        cost = _extract_claude_cost(d, u)
        is_boat = "sandbox" in d or "sandbox_id" in d or "boat" in str(d.get("source", "")).lower()
        return {
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cache_write_tokens": cw,
            "cache_read_tokens": cr,
            "total_tokens": total_tok,
            "cost_usd": cost,
            "source": "boat_json" if is_boat else "claude_json",
        }
    return None


def _try_parse_codex_jsonl(dicts: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    in_tok = out_tok = cr = total = 0
    cost_sum = 0.0
    has_cost = False
    matched_any = False

    for d in dicts:
        u = d.get("usage")
        if not isinstance(u, dict):
            continue
        e_in = _safe_nonneg_int(u.get("input_tokens"))
        e_out = _safe_nonneg_int(u.get("output_tokens"))
        if e_in is None or e_out is None:
            continue
        is_codex = (
            "cached_input_tokens" in u
            or d.get("type") in ("turn.completed", "response.completed")
            or ("cache_creation_input_tokens" not in u and "cache_read_input_tokens" not in u)
        )
        if not is_codex:
            continue
        matched_any = True
        e_cr = _safe_nonneg_int(u.get("cached_input_tokens")) or 0
        e_tot = _safe_nonneg_int(u.get("total_tokens"))
        in_tok += e_in
        out_tok += e_out
        cr += e_cr
        total += e_tot if e_tot is not None else (e_in + e_out)
        c = _safe_nonneg_float(d.get("total_cost_usd"))
        if c is None:
            c = _safe_nonneg_float(d.get("cost_usd"))
        if c is not None:
            cost_sum += c
            has_cost = True

    if not matched_any:
        return None
    return {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cache_write_tokens": 0,
        "cache_read_tokens": cr,
        "total_tokens": total,
        "cost_usd": round(cost_sum, 6) if has_cost else None,
        "source": "codex_jsonl",
    }


def _try_parse_boat_usage_json_line(text: str) -> dict[str, Any] | None:
    """Parse `BOAT_CLAUDE_USAGE_JSON: {...}` stderr/stdout line, preserving 6-decimal `cost_usd`."""
    if not text or _BOAT_USAGE_JSON_PREFIX not in text:
        return None
    bounded = _bounded_text(text)
    for raw_line in reversed(bounded.splitlines()):
        stripped = raw_line.strip()
        if not stripped.startswith(_BOAT_USAGE_JSON_PREFIX):
            continue
        payload = stripped[len(_BOAT_USAGE_JSON_PREFIX):].strip()
        if not payload.startswith("{"):
            continue
        try:
            d = json.loads(payload)
        except (json.JSONDecodeError, ValueError, RecursionError):
            continue
        if not isinstance(d, dict):
            continue
        nested = _try_parse_claude_or_boat_json([d])
        if nested is not None:
            return {**nested, "source": "boat_json"}
        in_tok = _safe_nonneg_int(d.get("input_tokens"))
        out_tok = _safe_nonneg_int(d.get("output_tokens"))
        if in_tok is None or out_tok is None:
            continue
        cw = _safe_nonneg_int(d.get("cache_creation_input_tokens"))
        if cw is None:
            cw = _safe_nonneg_int(d.get("cache_write_tokens")) or 0
        cr = _safe_nonneg_int(d.get("cache_read_input_tokens"))
        if cr is None:
            cr = _safe_nonneg_int(d.get("cache_read_tokens")) or 0
        comp = in_tok + out_tok + cw + cr
        explicit_tot = _safe_nonneg_int(d.get("total_tokens"))
        total_tok = explicit_tot if (explicit_tot is not None and explicit_tot >= comp) else comp
        cost: float | None = None
        for key in ("cost_usd", "total_cost_usd", "estimated_cost_usd"):
            c = _safe_nonneg_float(d.get(key))
            if c is not None:
                cost = c
                break
        return {
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cache_write_tokens": cw,
            "cache_read_tokens": cr,
            "total_tokens": total_tok,
            "cost_usd": cost,
            "source": "boat_json",
        }
    return None


def _try_parse_boat_summary_text(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    bounded = _bounded_text(text)
    for raw_line in reversed(bounded.splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        # Chinese Boat summary line
        zh_in = _parse_int_commas(_BOAT_ZH_IN_RE.search(line))
        zh_out = _parse_int_commas(_BOAT_ZH_OUT_RE.search(line))
        if zh_in is not None and zh_out is not None:
            zh_cw = _parse_int_commas(_BOAT_ZH_CW_RE.search(line)) or 0
            zh_cr = _parse_int_commas(_BOAT_ZH_CR_RE.search(line)) or 0
            zh_tot = _parse_int_commas(_BOAT_ZH_TOTAL_RE.search(line))
            comp = zh_in + zh_out + zh_cw + zh_cr
            usd_m = _USD_RE.search(line)
            cost = _safe_nonneg_float(float(usd_m.group(1))) if usd_m else None
            return {
                "input_tokens": zh_in,
                "output_tokens": zh_out,
                "cache_write_tokens": zh_cw,
                "cache_read_tokens": zh_cr,
                "total_tokens": zh_tot if (zh_tot is not None and zh_tot >= comp) else comp,
                "cost_usd": cost,
                "source": "boat_summary",
            }
        # English Boat-style summary line
        en_tot = _parse_int_commas(_BOAT_EN_TOTAL_RE.search(line))
        en_in = _parse_int_commas(_BOAT_EN_IN_RE.search(line))
        en_out = _parse_int_commas(_BOAT_EN_OUT_RE.search(line))
        if en_tot is not None and en_in is not None and en_out is not None:
            en_cw = _parse_int_commas(_BOAT_EN_CW_RE.search(line)) or 0
            en_cr = _parse_int_commas(_BOAT_EN_CR_RE.search(line)) or 0
            comp = en_in + en_out + en_cw + en_cr
            usd_m = _USD_RE.search(line)
            cost = _safe_nonneg_float(float(usd_m.group(1))) if usd_m else None
            return {
                "input_tokens": en_in,
                "output_tokens": en_out,
                "cache_write_tokens": en_cw,
                "cache_read_tokens": en_cr,
                "total_tokens": en_tot if en_tot >= comp else comp,
                "cost_usd": cost,
                "source": "boat_summary",
            }
    return None


def parse_usage_from_output(
    stdout: str,
    stderr: str,
    *,
    prompt_chars: int,
    stage: str,
    round_num: int,
    model: str,
    duration_s: float,
) -> StageUsage:
    """Safely extract real Token/Cache/USD usage from CLI output, falling back to estimated tokens (never raises)."""
    safe_dur = _safe_nonneg_float(duration_s)
    dur_val = round(safe_dur, 3) if safe_dur is not None else 0.0
    safe_stdout = stdout if isinstance(stdout, str) else ""
    safe_stderr = stderr if isinstance(stderr, str) else ""
    safe_model = model if isinstance(model, str) else ""
    safe_stage = stage if isinstance(stage, str) and stage else "unknown"
    safe_round = round_num if isinstance(round_num, int) and not isinstance(round_num, bool) and round_num >= 0 else 0

    try:
        parsed: dict[str, Any] | None = (
            _try_parse_boat_usage_json_line(safe_stderr)
            or _try_parse_boat_usage_json_line(safe_stdout)
        )
        if parsed is None:
            stdout_dicts = _collect_json_dicts(safe_stdout)
            stderr_dicts = _collect_json_dicts(safe_stderr)
            all_dicts = [*stdout_dicts, *stderr_dicts]
            if all_dicts:
                parsed = (
                    _try_parse_gemini(all_dicts)
                    or _try_parse_claude_or_boat_json(all_dicts)
                    or _try_parse_codex_jsonl(all_dicts)
                )
        if parsed is None:
            parsed = _try_parse_boat_summary_text(safe_stderr) or _try_parse_boat_summary_text(safe_stdout)

        if parsed is not None:
            return StageUsage(
                stage=safe_stage,
                round_num=safe_round,
                model=safe_model,
                input_tokens=parsed["input_tokens"],
                output_tokens=parsed["output_tokens"],
                cache_write_tokens=parsed["cache_write_tokens"],
                cache_read_tokens=parsed["cache_read_tokens"],
                total_tokens=parsed["total_tokens"],
                cost_usd=parsed["cost_usd"],
                duration_s=dur_val,
                estimated=False,
                source=parsed["source"],
            )
    except Exception:
        # VAL-41-12: malformed/corrupt output must never crash the runner
        pass

    safe_prompt_chars = prompt_chars if isinstance(prompt_chars, int) and not isinstance(prompt_chars, bool) and prompt_chars > 0 else 0
    in_est = max(1, safe_prompt_chars // 4)
    out_est = max(0, len(safe_stdout) // 4)
    return StageUsage(
        stage=safe_stage,
        round_num=safe_round,
        model=safe_model,
        input_tokens=in_est,
        output_tokens=out_est,
        cache_write_tokens=0,
        cache_read_tokens=0,
        total_tokens=in_est + out_est,
        cost_usd=None,
        duration_s=dur_val,
        estimated=True,
        source="estimated",
    )


def _stage_label(entry: StageUsage) -> str:
    if entry.round_num > 0:
        return f"{entry.stage} (r{entry.round_num})"
    return entry.stage


def _fmt_usd(val: float | None) -> str:
    return f"${val:.4f}" if val is not None else "n/a"


def render_usage_table_markdown(entries: Sequence[StageUsage]) -> str:
    """Render a clean Markdown per-stage usage table."""
    ledger = UsageLedger(list(entries))
    lines = [
        "| Stage | Model | In | Out | Cache R/W | Total | Est. USD | Source |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for e in ledger.entries:
        model_disp = (e.model or "unspecified").replace("|", "/")
        src_disp = e.source.replace("|", "/")
        lines.append(
            f"| {_stage_label(e)} | {model_disp} | {e.input_tokens:,} | {e.output_tokens:,} | "
            f"{e.cache_read_tokens:,} / {e.cache_write_tokens:,} | {e.total_tokens:,} | "
            f"{_fmt_usd(e.cost_usd)} | {src_disp} |"
        )
    lines.append(
        f"| **Total** | — | **{ledger.total_input_tokens:,}** | **{ledger.total_output_tokens:,}** | "
        f"**{ledger.total_cache_read_tokens:,} / {ledger.total_cache_write_tokens:,}** | "
        f"**{ledger.total_tokens:,}** | **{_fmt_usd(ledger.total_cost_usd)}** | — |"
    )
    return "\n".join(lines)


@dataclass
class UsageLedger:
    entries: list[StageUsage] = field(default_factory=list)

    @property
    def total_input_tokens(self) -> int:
        return sum(e.input_tokens for e in self.entries)

    @property
    def total_output_tokens(self) -> int:
        return sum(e.output_tokens for e in self.entries)

    @property
    def total_cache_write_tokens(self) -> int:
        return sum(e.cache_write_tokens for e in self.entries)

    @property
    def total_cache_read_tokens(self) -> int:
        return sum(e.cache_read_tokens for e in self.entries)

    @property
    def total_tokens(self) -> int:
        return sum(e.total_tokens for e in self.entries)

    @property
    def total_cost_usd(self) -> float | None:
        costs = [e.cost_usd for e in self.entries if e.cost_usd is not None]
        if not costs:
            return None
        return round(sum(costs), 6)

    @property
    def total_duration_s(self) -> float:
        return round(sum(e.duration_s for e in self.entries), 3)

    @property
    def has_estimated(self) -> bool:
        return any(e.estimated for e in self.entries)

    def summary_dict(self) -> dict[str, Any]:
        return {
            "stage_count": len(self.entries),
            "input_tokens": self.total_input_tokens,
            "output_tokens": self.total_output_tokens,
            "cache_write_tokens": self.total_cache_write_tokens,
            "cache_read_tokens": self.total_cache_read_tokens,
            "total_tokens": self.total_tokens,
            "cost_usd": self.total_cost_usd,
            "duration_s": self.total_duration_s,
            "has_estimated": self.has_estimated,
        }

    def check_budget(
        self,
        *,
        max_tokens: int | None = None,
        max_cost_usd: float | None = None,
        before_stage: bool = False,
    ) -> str | None:
        """Return a `BUDGET_EXCEEDED: ...` reason string if configured budget is exhausted, else `None`."""
        reasons: list[str] = []
        if max_tokens is not None:
            over = self.total_tokens >= max_tokens if before_stage else self.total_tokens > max_tokens
            if over:
                reasons.append(f"tokens {self.total_tokens:,} / max {max_tokens:,}")
        if max_cost_usd is not None:
            if self.entries and any(e.cost_usd is None for e in self.entries):
                return (
                    "BUDGET_EXCEEDED: cost telemetry unavailable for --max-cost-usd "
                    "(use --max-tokens or an adapter that reports USD cost)"
                )
            if self.total_cost_usd is not None:
                over_cost = (
                    self.total_cost_usd >= max_cost_usd if before_stage else self.total_cost_usd > max_cost_usd
                )
                if over_cost:
                    reasons.append(f"cost ${self.total_cost_usd:.4f} / max ${max_cost_usd:.4f}")
        if not reasons:
            return None
        return (
            f"BUDGET_EXCEEDED: {'; '.join(reasons)} "
            "(resume with a higher --max-tokens / --max-cost-usd to continue)"
        )

    def render_markdown_table(self) -> str:
        return render_usage_table_markdown(self.entries)


__all__ = [
    "StageUsage",
    "UsageLedger",
    "parse_usage_from_output",
    "render_usage_table_markdown",
]
