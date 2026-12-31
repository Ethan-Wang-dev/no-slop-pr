"""Compact structured inter-stage handoffs (<=1.5KB JSON) and cache-stable prompt composition (Layer 1)."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import re
from typing import Any

from no_slop_pr.pipeline.state import atomic_write_text, sanitize_json_value, sanitize_utf8_text

DEFAULT_HANDOFF_MAX_BYTES = 1536
HANDOFFS_DIRNAME = "handoffs"
DYNAMIC_PAYLOAD_SEPARATOR = "\n\n=== DYNAMIC TASK PAYLOAD ===\n\n"

_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_LIST_FIELDS = (
    "target_files",
    "locked_repro_files",
    "confirmed_facts",
    "blocking_reasons",
    "invariants",
)


@dataclass
class StageHandoff:
    from_stage: str
    to_stage: str
    round_num: int = 0
    target_files: list[str] = field(default_factory=list)
    locked_repro_files: list[str] = field(default_factory=list)
    repro_cmd: str = ""
    repro_red_exit: int | None = None
    confirmed_facts: list[str] = field(default_factory=list)
    blocking_reasons: list[str] = field(default_factory=list)
    invariants: list[str] = field(default_factory=list)
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_stage": self.from_stage,
            "to_stage": self.to_stage,
            "round_num": self.round_num,
            "target_files": list(self.target_files),
            "locked_repro_files": list(self.locked_repro_files),
            "repro_cmd": self.repro_cmd,
            "repro_red_exit": self.repro_red_exit,
            "confirmed_facts": list(self.confirmed_facts),
            "blocking_reasons": list(self.blocking_reasons),
            "invariants": list(self.invariants),
            "summary": self.summary,
        }


def _dump_compact(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _clip_text(text: str, max_chars: int) -> str:
    clean = " ".join(sanitize_utf8_text(text).split())
    if max_chars <= 0:
        return ""
    if len(clean) <= max_chars:
        return clean
    if max_chars <= 3:
        return clean[:max_chars]
    return clean[: max_chars - 3].rstrip() + "..."


def _clip_list(items: list[str], max_items: int, max_item_chars: int) -> list[str]:
    if max_items <= 0 or max_item_chars <= 0:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        clipped = _clip_text(str(raw), max_item_chars)
        if clipped and clipped not in seen:
            seen.add(clipped)
            out.append(clipped)
            if len(out) >= max_items:
                break
    return out


def build_handoff_json(handoff: StageHandoff, *, max_bytes: int = DEFAULT_HANDOFF_MAX_BYTES) -> str:
    """Serialize `StageHandoff` as compact valid JSON guaranteed <= `max_bytes` UTF-8 bytes."""
    if max_bytes < 2:
        raise ValueError(f"max_bytes must be at least 2 to hold valid JSON, got {max_bytes}")

    raw_payload: dict[str, Any] = sanitize_json_value(handoff.to_dict())
    # Normalize strings & deduplicate list items cleanly first
    payload: dict[str, Any] = {
        "from_stage": _clip_text(str(raw_payload.get("from_stage", "")), 40),
        "to_stage": _clip_text(str(raw_payload.get("to_stage", "")), 40),
        "round_num": int(raw_payload.get("round_num", 0)),
        "target_files": _clip_list(list(raw_payload.get("target_files") or []), 32, 240),
        "locked_repro_files": _clip_list(list(raw_payload.get("locked_repro_files") or []), 32, 240),
        "repro_cmd": _clip_text(str(raw_payload.get("repro_cmd", "")), 300),
        "repro_red_exit": raw_payload.get("repro_red_exit"),
        "confirmed_facts": _clip_list(list(raw_payload.get("confirmed_facts") or []), 16, 240),
        "blocking_reasons": _clip_list(list(raw_payload.get("blocking_reasons") or []), 16, 240),
        "invariants": _clip_list(list(raw_payload.get("invariants") or []), 16, 240),
        "summary": _clip_text(str(raw_payload.get("summary", "")), 400),
    }

    encoded = _dump_compact(payload)
    if len(encoded.encode("utf-8")) <= max_bytes:
        return encoded

    # Progressive deterministic trimming (preserves valid JSON and highest-signal fields)
    trim_tiers: tuple[tuple[int, int, int, int], ...] = (
        (160, 8, 260, 200),
        (110, 6, 180, 150),
        (75, 5, 130, 120),
        (50, 4, 90, 90),
        (32, 3, 60, 64),
        (20, 2, 40, 40),
        (12, 1, 24, 24),
    )
    for item_chars, list_cap, summary_chars, cmd_chars in trim_tiers:
        candidate = dict(payload)
        candidate["summary"] = _clip_text(payload["summary"], summary_chars)
        candidate["repro_cmd"] = _clip_text(payload["repro_cmd"], cmd_chars)
        for key in _LIST_FIELDS:
            candidate[key] = _clip_list(payload[key], list_cap, item_chars)
        encoded = _dump_compact(candidate)
        if len(encoded.encode("utf-8")) <= max_bytes:
            return encoded

    # Drop optional/lower-priority fields cleanly in order until within max_bytes
    minimal = dict(candidate)
    for key, empty_val in (
        ("invariants", []),
        ("confirmed_facts", []),
        ("blocking_reasons", []),
        ("summary", ""),
        ("target_files", []),
        ("locked_repro_files", []),
        ("repro_cmd", ""),
    ):
        minimal[key] = empty_val
        encoded = _dump_compact(minimal)
        if len(encoded.encode("utf-8")) <= max_bytes:
            return encoded

    # Ultra-small budget fallback: keep only core stage markers or empty valid JSON object
    tiny = {
        "from_stage": _clip_text(payload["from_stage"], 16),
        "to_stage": _clip_text(payload["to_stage"], 16),
    }
    encoded = _dump_compact(tiny)
    if len(encoded.encode("utf-8")) <= max_bytes:
        return encoded
    return "{}"


def save_handoff(
    state_dir: str,
    stage_slug: str,
    handoff: StageHandoff,
    *,
    max_bytes: int = DEFAULT_HANDOFF_MAX_BYTES,
) -> tuple[str, str]:
    """Persist a bounded compact `StageHandoff` atomically to `<state_dir>/handoffs/<stage_slug>.json`."""
    safe_slug = _SAFE_SLUG_RE.sub("-", stage_slug.strip()).strip(".-") or "stage"
    json_text = build_handoff_json(handoff, max_bytes=max_bytes)
    path = os.path.join(state_dir, HANDOFFS_DIRNAME, f"{safe_slug}.json")
    atomic_write_text(path, json_text + "\n")
    return path, json_text


def compose_cache_stable_prompt(static_prefix: str, dynamic_tail: str) -> str:
    """Compose a prompt with byte-identical static prefix first and dynamic payload strictly after separator."""
    return f"{static_prefix}{DYNAMIC_PAYLOAD_SEPARATOR}{dynamic_tail}"


def split_cache_stable_prompt(prompt: str) -> tuple[str, str]:
    """Split a cache-stable prompt into `(static_prefix, dynamic_tail)` around `DYNAMIC_PAYLOAD_SEPARATOR`."""
    if DYNAMIC_PAYLOAD_SEPARATOR not in prompt:
        return prompt, ""
    prefix, tail = prompt.split(DYNAMIC_PAYLOAD_SEPARATOR, 1)
    return prefix, tail
