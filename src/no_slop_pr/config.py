"""Configuration profiles and minimal stdlib `.no-slop-pr.yml` parser."""

from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
import math
import os
import re
from typing import Any, Iterator

from no_slop_pr.git_ops import read_file_at_ref

DEFAULT_CONFIG_FILENAME = ".no-slop-pr.yml"
VALID_PROFILES = ("oss-pr", "internal-dev")
VALID_TIERS = ("L1", "L2", "feature")
VALID_REVIEW_LANES = ("auto", "fast", "dual")
L2_MAX_PROD_NET_LINES = 70
L2_MAX_PROD_ADDED_LINES = 110
FEATURE_BUDGET_DEFAULTS: dict[str, Any] = dict(
    max_prod_net_lines=400,
    max_prod_added_lines=600,
    max_test_net_lines=400,
    max_test_added_lines=600,
    allow_doc_changes=True,
    require_prod_files=True,
    warn_prod_net_lines=400,
)
VALID_ISSUE_POLICIES = ("require-endorsement", "always-strict", "trust-issue")
MIN_RUN_ROUNDS = 1
MAX_RUN_ROUNDS = 5
DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (
    ".github/workflows/",
    ".github/actions/",
    ".git/",
    ".githooks/",
    ".husky/",
    ".pre-commit-config.yaml",
    ".no-slop-pr.yml",
    ".mcp.json",
    ".claude/",
    ".codex/",
    ".gemini/",
    ".cursor/",
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
)


class ConfigError(ValueError):
    """Raised when `.no-slop-pr.yml` or CLI configuration is invalid."""


@dataclass(frozen=True)
class BudgetConfig:
    max_prod_net_lines: int | None = 35
    max_prod_added_lines: int | None = 65
    max_test_net_lines: int | None = 90
    max_test_added_lines: int | None = 130
    allow_doc_changes: bool = False
    require_prod_files: bool = True
    warn_prod_net_lines: int | None = None
    warn_prod_files: int | None = None
    enforce: str = "warn"
    # Provenance only: set by build_config, never accepted from or rendered to YAML.
    explicit_keys: tuple[str, ...] = field(default=(), compare=False, repr=False)


def budget_blocks(b: BudgetConfig, key: str) -> bool:
    """Return whether exceeding budget `key` is an error rather than a warning."""
    if "enforce" in b.explicit_keys:
        return b.enforce == "block"
    return key in b.explicit_keys


@dataclass(frozen=True)
class ChecksConfig:
    block_weakened_tests: bool = True
    block_flaky_sleep_in_tests: bool = True
    block_secrets: bool = True
    block_local_paths: bool = True
    block_ai_trailers: bool = True
    extra_blocked_patterns: tuple[str, ...] = ()
    ignore_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class VerifyConfig:
    require_distinct_reviewer_model: bool = True
    max_receipt_age_hours: float = 6.0
    max_niche_preconditions_without_issue: int = 1
    max_dup_check_age_minutes: float = 15.0
    require_feature_branch: bool = False
    require_distinct_session_ids: bool = False


@dataclass(frozen=True)
class RunPolicy:
    issue_policy: str = "require-endorsement"
    max_rounds: int = 2
    protected_paths: tuple[str, ...] = DEFAULT_PROTECTED_PATHS
    setup_cmd: str = ""
    hydrate_max_bytes: int = 25000
    max_tokens: int | None = None
    max_cost_usd: float | None = None
    review_lane: str = "auto"
    coder_retry_model: str = ""


@dataclass(frozen=True)
class AiPolicyConfig:
    contribution: str = "unspecified"
    disclosure: str = "unspecified"
    location: str = "either"
    description: str = "unspecified"
    marker: str = "AI Assistance Disclosure"
    trailer: str = "notice"


@dataclass(frozen=True)
class ReproVerifyConfig:
    test_globs: tuple[str, ...] = ("tests/**", "**/*_test.go", "**/*.test.ts")
    support_globs: tuple[str, ...] = ("tests/fixtures/**",)
    setup_cmd: str = ""
    build_cmd: str = ""
    test_cmd: str = ""
    junit_path: str = ""
    timeout_sec: int = 600
    reruns: int = 1


@dataclass(frozen=True)
class BoundaryRuleConfig:
    """One validated `boundaries.<rule-id>` entry."""

    rule_id: str
    from_globs: tuple[str, ...]  # YAML key "from" is a Python keyword
    deny: tuple[str, ...]
    reason: str
    exclude: tuple[str, ...] = ()
    level: str | None = None  # None = unset; the default is resolved per file


@dataclass(frozen=True)
class Config:
    profile: str = "oss-pr"
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    checks: ChecksConfig = field(default_factory=ChecksConfig)
    verify: VerifyConfig = field(default_factory=VerifyConfig)
    run: RunPolicy = field(default_factory=RunPolicy)
    source_path: str | None = None
    ai_policy: AiPolicyConfig = field(default_factory=AiPolicyConfig)
    repro_verify: ReproVerifyConfig = field(default_factory=ReproVerifyConfig)
    boundaries: tuple[BoundaryRuleConfig, ...] = ()


_SECTION_TYPES: dict[str, type] = {
    "budget": BudgetConfig,
    "checks": ChecksConfig,
    "verify": VerifyConfig,
    "run": RunPolicy,
    "ai_policy": AiPolicyConfig,
    "repro_verify": ReproVerifyConfig,
}
_INTERNAL_SECTION_KEYS: dict[str, frozenset[str]] = {"budget": frozenset({"explicit_keys"})}


def _public_fields(cls: type, sec: str) -> list[Any]:
    """Dataclass fields of a section that users may set (excludes internal provenance)."""
    internal = _INTERNAL_SECTION_KEYS.get(sec, frozenset())
    return [f for f in fields(cls) if f.name not in internal]


_LEGACY_SECTION_KEYS: dict[str, frozenset[str]] = {"checks": frozenset({"block_secrets_and_paths"})}
_SECTION_KEYS = {
    sec: frozenset(f.name for f in _public_fields(cls, sec)) | _LEGACY_SECTION_KEYS.get(sec, frozenset())
    for sec, cls in _SECTION_TYPES.items()
}
_LIST_KEYS = frozenset({"extra_blocked_patterns", "ignore_paths", "protected_paths", "test_globs", "support_globs"})
_OPTIONAL_STR_KEYS = frozenset(
    {
        "run.setup_cmd",
        "run.coder_retry_model",
        "repro_verify.setup_cmd",
        "repro_verify.build_cmd",
        "repro_verify.test_cmd",
        "repro_verify.junit_path",
    }
)
_ENUM_KEYS: dict[str, tuple[str, ...]] = {
    "budget.enforce": ("warn", "block"),
    "ai_policy.contribution": ("unspecified", "allowed", "forbidden"),
    "ai_policy.disclosure": ("unspecified", "if_used", "always"),
    "ai_policy.location": ("either", "pr_body", "commit_trailer"),
    "ai_policy.description": ("unspecified", "human_written"),
    "ai_policy.trailer": ("notice", "allow", "deny"),
}
# Only these sections may use `section -> rule-id -> field` (3-level) mappings.
_RULE_MAP_SECTIONS = frozenset({"boundaries"})
_BOUNDARY_LIST_KEYS = frozenset({"from", "exclude", "deny"})
_BOUNDARY_RULE_KEYS = ("from", "exclude", "deny", "reason", "level")
_BOUNDARY_LEVELS = ("block", "warn")
_RULE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_TOP_KEYS = frozenset({"profile", *_SECTION_TYPES, *_RULE_MAP_SECTIONS})


def profile_defaults(profile: str) -> Config:
    if profile == "oss-pr":
        return Config()
    if profile == "internal-dev":
        return Config(
            profile="internal-dev",
            budget=BudgetConfig(None, None, None, None, True, False, 400, 10),
            run=RunPolicy(issue_policy="trust-issue"),
        )
    raise ConfigError(f"Unknown profile {profile!r}; expected one of: {', '.join(VALID_PROFILES)}")


def _lift_cap(current: int | None, default: int | None, target: int) -> int | None:
    """Raise a cap to `target` unless it is disabled or stricter than the profile default."""
    if current is None or default is None or current < default:
        return current
    return max(current, target)


def _apply_feature_budget(b: BudgetConfig) -> BudgetConfig:
    default_budget = BudgetConfig()
    caps = {
        key: _lift_cap(getattr(b, key), getattr(default_budget, key), FEATURE_BUDGET_DEFAULTS[key])
        for key in ("max_prod_net_lines", "max_prod_added_lines", "max_test_net_lines", "max_test_added_lines")
    }
    warn_net = b.warn_prod_net_lines
    if warn_net is None:
        warn_net = FEATURE_BUDGET_DEFAULTS["warn_prod_net_lines"]
    return replace(
        b,
        **caps,
        allow_doc_changes=(
            b.allow_doc_changes
            if "allow_doc_changes" in b.explicit_keys and budget_blocks(b, "allow_doc_changes")
            else FEATURE_BUDGET_DEFAULTS["allow_doc_changes"]
        ),
        # Keep an explicit repo opt-out; the tier never tightens a budget.
        require_prod_files=b.require_prod_files and FEATURE_BUDGET_DEFAULTS["require_prod_files"],
        warn_prod_net_lines=warn_net,
    )


def apply_tier_budget(cfg: Config, tier: str | None) -> Config:
    """Apply an optional `L1`/`L2`/`feature` budget tier for `oss-pr` without weakening stricter repo caps."""
    if tier is None or tier == "L1":
        return cfg
    if tier not in VALID_TIERS:
        raise ConfigError(f"Unknown tier {tier!r}; expected one of: {', '.join(VALID_TIERS)}")
    if cfg.profile != "oss-pr":
        return cfg
    if tier == "feature":
        return replace(cfg, budget=_apply_feature_budget(cfg.budget))
    default_budget = BudgetConfig()
    b = cfg.budget
    net_limit = b.max_prod_net_lines
    added_limit = b.max_prod_added_lines
    if net_limit is not None and default_budget.max_prod_net_lines is not None and net_limit >= default_budget.max_prod_net_lines:
        net_limit = max(net_limit, L2_MAX_PROD_NET_LINES)
    if added_limit is not None and default_budget.max_prod_added_lines is not None and added_limit >= default_budget.max_prod_added_lines:
        added_limit = max(added_limit, L2_MAX_PROD_ADDED_LINES)
    return replace(
        cfg,
        budget=replace(b, max_prod_net_lines=net_limit, max_prod_added_lines=added_limit),
    )


def _fmt_yaml_str(val: str) -> str:
    if not val:
        return '""'
    if (
        val.strip() != val
        or val.lower() in ("true", "false", "null", "~")
        # Unquoted commas split inline lists, and unquoted numbers reload as int/float.
        or any(ch in val for ch in ("#", ":", ",", '"', "'", "[", "]", "{", "}", "\n", "\r", "\t"))
        or val[0] in ("-", "?", "&", "*", "!", "|", ">", "%", "@", "`")
        or re.fullmatch(r"[+-]?\d+(?:\.\d+)?", val)
    ):
        escaped = val.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
        return f'"{escaped}"'
    return val


def _render_boundaries(rules: tuple[BoundaryRuleConfig, ...]) -> list[str]:
    def _inline(items: tuple[str, ...]) -> str:
        return f"[{', '.join(_fmt_yaml_str(item) for item in items)}]"

    lines = ["", "boundaries:"]
    for rule in rules:
        lines.append(f"  {rule.rule_id}:")
        lines.append(f"    from: {_inline(rule.from_globs)}")
        if rule.exclude:
            lines.append(f"    exclude: {_inline(rule.exclude)}")
        lines.append(f"    deny: {_inline(rule.deny)}")
        lines.append(f"    reason: {_fmt_yaml_str(rule.reason)}")
        if rule.level is not None:
            lines.append(f"    level: {_fmt_yaml_str(rule.level)}")
    return lines


def render_config_yaml(profile: str | Config = "oss-pr") -> str:
    """Render a `.no-slop-pr.yml` from a profile's defaults or from an existing `Config`."""
    cfg = profile if isinstance(profile, Config) else profile_defaults(profile)

    def _fmt(v: Any) -> str:
        if v is None:
            return "null"
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, float) and v.is_integer():
            return str(int(v))
        if isinstance(v, str):
            return _fmt_yaml_str(v)
        return "[]" if isinstance(v, tuple) else str(v)

    lines = [
        "# Configuration for no-slop-pr (loaded from <base>:.no-slop-pr.yml)",
        f"profile: {cfg.profile} # oss-pr | internal-dev",
    ]
    for sec in ("budget", "checks", "verify", "run", "ai_policy", "repro_verify"):
        lines.extend(["", f"{sec}:"])
        obj = getattr(cfg, sec)
        for f in _public_fields(type(obj), sec):
            val = getattr(obj, f.name)
            if isinstance(val, tuple) and val:
                lines.append(f"  {f.name}:")
                lines.extend(f"    - {_fmt_yaml_str(item)}" for item in val)
            else:
                lines.append(f"  {f.name}: {_fmt(val)}")
    if cfg.boundaries:
        lines.extend(_render_boundaries(cfg.boundaries))
    return "\n".join(lines) + "\n"


def _iter_unquoted(text: str) -> Iterator[tuple[int, str, bool]]:
    """Yield `(index, char, is_unquoted)` tracking single/double quotes and escapes."""
    in_s = in_d = esc = False
    for i, ch in enumerate(text):
        if esc:
            esc = False
            yield i, ch, False
        elif in_d:
            if ch == "\\":
                esc = True
            elif ch == '"':
                in_d = False
            yield i, ch, False
        elif in_s:
            if ch == "'":
                in_s = False
            yield i, ch, False
        elif ch == '"':
            in_d = True
            yield i, ch, False
        elif ch == "'":
            in_s = True
            yield i, ch, False
        else:
            yield i, ch, True


def _strip_comment(line: str) -> str:
    for i, ch, unquoted in _iter_unquoted(line):
        if unquoted and ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i].rstrip()
    return line.rstrip()


def _parse_inline_list(raw: str, line_no: int) -> list[Any]:
    if not raw.endswith("]"):
        raise ConfigError(f"Line {line_no}: unterminated inline list")
    inner = raw[1:-1].strip()
    if not inner:
        return []
    parts: list[str] = []
    start = 0
    last_unquoted = True
    for i, ch, unquoted in _iter_unquoted(inner):
        last_unquoted = unquoted
        if unquoted and ch in ("[", "{"):
            raise ConfigError(f"Line {line_no}: nested collections are not supported")
        if unquoted and ch == ",":
            tok = inner[start:i].strip()
            if not tok:
                raise ConfigError(f"Line {line_no}: empty item in inline list")
            parts.append(tok)
            start = i + 1
    tail = inner[start:].strip()
    if not tail:
        raise ConfigError(f"Line {line_no}: trailing comma in inline list")
    if not last_unquoted and not tail.endswith(('"', "'")):
        raise ConfigError(f"Line {line_no}: unterminated quote in inline list")
    parts.append(tail)
    return [_parse_scalar(p, line_no) for p in parts]


def _parse_scalar(raw: str, line_no: int) -> Any:
    val = raw.strip()
    if val in ("|", ">", "|-", ">-", "|+", ">+"):
        raise ConfigError(f"Line {line_no}: block scalars ({val}) are not supported")
    if val.startswith(("&", "*", "{")):
        raise ConfigError(f"Line {line_no}: unsupported YAML syntax ({val[:12]})")
    if val.startswith("["):
        return _parse_inline_list(val, line_no)
    if (val.startswith('"') and not val.endswith('"')) or (val.startswith("'") and not val.endswith("'")):
        raise ConfigError(f"Line {line_no}: unterminated quoted string")
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        esc_map = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"'}
        return re.sub(r"\\(.)", lambda m: esc_map.get(m.group(1), "\\" + m.group(1)), val[1:-1])
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")

    low = val.lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("null", "~"):
        return None
    if re.fullmatch(r"[+-]?\d+", val):
        try:
            return int(val)
        except ValueError as exc:
            raise ConfigError(f"Line {line_no}: integer value out of range") from exc
    if re.fullmatch(r"[+-]?\d+\.\d+", val):
        return float(val)
    return val


def _split_kv(content: str, line_no: int) -> tuple[str, str]:
    for i, ch, unquoted in _iter_unquoted(content):
        if unquoted and ch == ":" and (i + 1 == len(content) or content[i + 1].isspace()):
            key = content[:i].strip()
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", key):
                raise ConfigError(f"Line {line_no}: invalid key {key!r}")
            return key, content[i + 1 :].strip()
    raise ConfigError(f"Line {line_no}: expected 'key: value' mapping")


def _split_rule_id(content: str, line_no: int) -> tuple[str, str]:
    """Like `_split_kv`, but for rule IDs, which may contain `.` or start with a digit."""
    for i, ch, unquoted in _iter_unquoted(content):
        if unquoted and ch == ":" and (i + 1 == len(content) or content[i + 1].isspace()):
            rule_id = content[:i].strip()
            if not _RULE_ID_RE.fullmatch(rule_id):
                raise ConfigError(f"Line {line_no}: invalid rule ID {rule_id!r} in boundaries")
            return rule_id, content[i + 1 :].strip()
    raise ConfigError(f"Line {line_no}: expected '<rule-id>:' mapping in boundaries")


def _parse_rule_map(rows: list[tuple[int, int, str]]) -> dict[str, dict[str, Any]]:
    """Parse the `(line_no, indent, content)` rows nested under `boundaries:`."""
    rules: dict[str, dict[str, Any]] = {}
    rule: dict[str, Any] = {}
    rule_id = ""
    rule_indent: int | None = None
    field_indent: int | None = None
    item_indent: int | None = None
    open_list: list[Any] | None = None

    for line_no, indent, content in rows:
        if rule_indent is None:
            rule_indent = indent
        if indent < rule_indent:
            raise ConfigError(f"Line {line_no}: inconsistent indentation in boundaries")
        if indent == rule_indent:
            rule_id, value = _split_rule_id(content, line_no)
            if value:
                raise ConfigError(f"Line {line_no}: boundaries.{rule_id} must be a mapping")
            if rule_id in rules:
                raise ConfigError(f"Line {line_no}: duplicate rule boundaries.{rule_id}")
            rule = rules[rule_id] = {}
            field_indent = item_indent = open_list = None
            continue

        if content == "-" or content.startswith("- "):
            if open_list is None or field_indent is None or indent < field_indent:
                raise ConfigError(f"Line {line_no}: unexpected list item in boundaries.{rule_id}")
            if item_indent is None:
                item_indent = indent
            if indent != item_indent:
                raise ConfigError(f"Line {line_no}: inconsistent list indentation in boundaries.{rule_id}")
            item_raw = content[1:].strip()
            if not item_raw:
                raise ConfigError(f"Line {line_no}: empty list item in boundaries.{rule_id}")
            open_list.append(_parse_scalar(item_raw, line_no))
            continue

        if field_indent is None:
            field_indent = indent
        if indent != field_indent:
            raise ConfigError(
                f"Line {line_no}: inconsistent indentation or nesting too deep in boundaries.{rule_id}"
            )
        key, value = _split_kv(content, line_no)
        if key in rule:
            raise ConfigError(f"Line {line_no}: duplicate key {key!r} in boundaries.{rule_id}")
        item_indent = open_list = None
        if not value and key in _BOUNDARY_LIST_KEYS:
            open_list = rule[key] = []
        else:
            rule[key] = _parse_scalar(value, line_no)
    return rules


def parse_minimal_yaml(text: str) -> dict[str, Any]:
    """Parse the documented `.no-slop-pr.yml` subset into a nested dict."""
    text = text.lstrip("\ufeff")
    data: dict[str, Any] = {}
    section: str | None = None
    sec_indent: int | None = None
    list_target: tuple[str, str, int] | None = None
    rule_rows: list[tuple[int, int, str]] = []

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        if "\t" in raw_line[: len(raw_line) - len(raw_line.lstrip(" \t"))]:
            raise ConfigError(f"Line {line_no}: tabs are not allowed for indentation")
        cleaned = _strip_comment(raw_line)
        if not cleaned.strip():
            continue

        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped = cleaned.lstrip(" ")

        if section in _RULE_MAP_SECTIONS and indent > 0:
            rule_rows.append((line_no, indent, stripped))
            continue

        if stripped.startswith("- ") or stripped == "-":
            if list_target is None or indent < list_target[2]:
                raise ConfigError(f"Line {line_no}: unexpected list item")
            item_raw = stripped[1:].strip()
            if not item_raw:
                raise ConfigError(f"Line {line_no}: empty list item is not supported")
            data[list_target[0]][list_target[1]].append(_parse_scalar(item_raw, line_no))
            continue

        list_target = None
        if indent == 0:
            section = sec_indent = None
            key, val_raw = _split_kv(stripped, line_no)
            if key not in _TOP_KEYS:
                raise ConfigError(f"Line {line_no}: unknown top-level key {key!r}")
            if key in data:
                raise ConfigError(f"Line {line_no}: duplicate key {key!r}")
            if key in _RULE_MAP_SECTIONS:
                if val_raw not in ("", "null", "~"):
                    raise ConfigError(f"Line {line_no}: section {key!r} must be a mapping block")
                data[key] = {}
                # An explicit null closes the section, so indented rows after it are rejected.
                section = None if val_raw else key
            elif key in _SECTION_TYPES:
                if val_raw:
                    raise ConfigError(f"Line {line_no}: section {key!r} must be a mapping block")
                data[key], section = {}, key
            elif not val_raw:
                raise ConfigError(f"Line {line_no}: key {key!r} requires a value")
            else:
                data[key] = _parse_scalar(val_raw, line_no)
        else:
            if section is None:
                raise ConfigError(f"Line {line_no}: unexpected indentation outside a section")
            sec_indent = indent if sec_indent is None else sec_indent
            if indent != sec_indent:
                raise ConfigError(f"Line {line_no}: inconsistent indentation (expected {sec_indent}, got {indent})")
            key, val_raw = _split_kv(stripped, line_no)
            if key not in _SECTION_KEYS[section]:
                valid_keys = ", ".join(sorted(f.name for f in _public_fields(_SECTION_TYPES[section], section)))
                raise ConfigError(f"Line {line_no}: unknown key '{section}.{key}' (valid keys: {valid_keys})")
            if key in data[section]:
                raise ConfigError(f"Line {line_no}: duplicate key {key!r} in {section!r}")
            if not val_raw:
                if key not in _LIST_KEYS:
                    raise ConfigError(f"Line {line_no}: key {section}.{key} requires a value (use 'null' for unlimited)")
                data[section][key] = []
                list_target = (section, key, indent)
            else:
                data[section][key] = _parse_scalar(val_raw, line_no)

    if rule_rows:
        data["boundaries"] = _parse_rule_map(rule_rows)
    return data


def _coerce_field(name: str, type_str: str, val: Any) -> Any:
    if type_str == "str":
        if name in _OPTIONAL_STR_KEYS:
            if val is None:
                return ""
            if not isinstance(val, str):
                raise ConfigError(f"Config key {name!r} must be a string, got {val!r}")
            return val.strip()
        if not isinstance(val, str) or not val.strip():
            raise ConfigError(f"Config key {name!r} must be a non-empty string, got {val!r}")
        return val.strip()
    if type_str == "bool":
        if not isinstance(val, bool):
            raise ConfigError(f"Config key {name!r} must be a boolean, got {val!r}")
        return val
    if type_str in ("int | None", "int"):
        if type_str == "int | None" and val is None:
            return None
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise ConfigError(f"Config key {name!r} must be a non-negative integer, got {val!r}")
        return val
    if type_str in ("float | None", "float"):
        if type_str == "float | None" and val is None:
            return None
        if isinstance(val, bool) or not isinstance(val, (int, float)) or math.isnan(val) or math.isinf(val) or val <= 0:
            raise ConfigError(f"Config key {name!r} must be a positive number, got {val!r}")
        return float(val)
    if type_str == "tuple[str, ...]":
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise ConfigError(f"Config key {name!r} must be a list of strings, got {val!r}")
        return tuple(val)
    raise ConfigError(f"Unsupported type {type_str!r} for {name!r}")


def _is_single_line_text(val: str) -> bool:
    """Return whether `val` is non-blank and has no line break the YAML reader would split on."""
    return bool(val.strip()) and val.splitlines() == [val]


def _has_empty_segment(entry: str) -> bool:
    """Return whether a deny prefix has a blank segment (`a//b`, `/a`, `a.`, `a::`, ...)."""
    separator = next((sep for sep in ("::", "/") if sep in entry), ".")
    return any(not segment.strip() for segment in entry.split(separator))


def _boundary_list(rule_id: str, key: str, body: dict[str, Any], *, required: bool) -> tuple[str, ...]:
    name = f"boundaries.{rule_id}.{key}"
    if key not in body:
        if required:
            raise ConfigError(f"Config key {name!r} is required")
        return ()
    val = body[key]
    if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
        raise ConfigError(f"Config key {name!r} must be a list of strings, got {val!r}")
    if required and not val:
        raise ConfigError(f"Config key {name!r} must contain at least one entry")
    if not all(_is_single_line_text(item) for item in val):
        raise ConfigError(f"Config key {name!r} cannot contain blank or multi-line entries")
    return tuple(val)


def build_boundary_rules(raw: Any) -> tuple[BoundaryRuleConfig, ...]:
    """Validate a parsed `boundaries` mapping and return its rules in file order."""
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ConfigError(f"Config section 'boundaries' must be a mapping of rule IDs, got {raw!r}")

    rules: list[BoundaryRuleConfig] = []
    for rule_id, body in raw.items():
        if not isinstance(rule_id, str) or not _RULE_ID_RE.fullmatch(rule_id):
            raise ConfigError(f"Invalid rule ID {rule_id!r} in boundaries")
        if not isinstance(body, dict):
            raise ConfigError(f"Config key 'boundaries.{rule_id}' must be a mapping, got {body!r}")
        for key in body:
            if key not in _BOUNDARY_RULE_KEYS:
                raise ConfigError(
                    f"Unknown key 'boundaries.{rule_id}.{key}' (valid keys: {', '.join(_BOUNDARY_RULE_KEYS)})"
                )

        from_globs = _boundary_list(rule_id, "from", body, required=True)
        exclude = _boundary_list(rule_id, "exclude", body, required=False)
        deny = _boundary_list(rule_id, "deny", body, required=True)
        for entry in deny:
            if "*" in entry:
                raise ConfigError(
                    f"Config key 'boundaries.{rule_id}.deny' takes segment prefixes, not globs; got {entry!r}"
                )
            if _has_empty_segment(entry):
                raise ConfigError(f"Config key 'boundaries.{rule_id}.deny' has an empty segment in {entry!r}")

        reason = body.get("reason")
        if not isinstance(reason, str) or not _is_single_line_text(reason):
            raise ConfigError(
                f"Config key 'boundaries.{rule_id}.reason' must be a non-empty single-line string, got {reason!r}"
            )
        level = body.get("level")
        if "level" in body and level not in _BOUNDARY_LEVELS:
            raise ConfigError(
                f"Config key 'boundaries.{rule_id}.level' must be one of {', '.join(_BOUNDARY_LEVELS)}, got {level!r}"
            )
        rules.append(
            BoundaryRuleConfig(
                rule_id=rule_id,
                from_globs=from_globs,
                deny=deny,
                reason=reason,
                exclude=exclude,
                level=level,
            )
        )
    return tuple(rules)


def build_config(raw: dict[str, Any], profile_override: str | None = None, source_path: str | None = None) -> Config:
    raw_profile = raw.get("profile")
    if raw_profile is not None and not isinstance(raw_profile, str):
        raise ConfigError(f"Config key 'profile' must be a string, got {raw_profile!r}")
    selected = profile_override or raw_profile or "oss-pr"
    base = profile_defaults(selected)

    merged: dict[str, Any] = {}
    for sec, cls in _SECTION_TYPES.items():
        sec_raw, sec_base = dict(raw.get(sec) or {}), getattr(base, sec)
        for key in sorted(_INTERNAL_SECTION_KEYS.get(sec, frozenset()).intersection(sec_raw)):
            raise ConfigError(f"Config key '{sec}.{key}' is internal and cannot be set")
        if sec == "checks" and "block_secrets_and_paths" in sec_raw:
            legacy = _coerce_field("checks.block_secrets_and_paths", "bool", sec_raw.pop("block_secrets_and_paths"))
            sec_raw.setdefault("block_secrets", legacy)
            sec_raw.setdefault("block_local_paths", legacy)
        values = {
            f.name: _coerce_field(f"{sec}.{f.name}", str(f.type), sec_raw[f.name])
            if f.name in sec_raw
            else getattr(sec_base, f.name)
            for f in _public_fields(cls, sec)
        }
        if sec == "budget":
            values["explicit_keys"] = tuple(sorted(sec_raw))
        merged[sec] = cls(**values)

    for name, allowed in _ENUM_KEYS.items():
        sec, key = name.split(".")
        val = getattr(merged[sec], key)
        if val not in allowed:
            raise ConfigError(f"Config key {name!r} must be one of {', '.join(allowed)}, got {val!r}")

    for pat in merged["checks"].extra_blocked_patterns:
        if not pat:
            raise ConfigError("checks.extra_blocked_patterns cannot contain empty patterns")
        try:
            re.compile(pat)
        except re.error as exc:
            raise ConfigError(f"Invalid regex in checks.extra_blocked_patterns ({pat!r}): {exc}") from exc

    run_policy: RunPolicy = merged["run"]
    if run_policy.issue_policy not in VALID_ISSUE_POLICIES:
        raise ConfigError(
            f"Config key 'run.issue_policy' must be one of {', '.join(VALID_ISSUE_POLICIES)}, got {run_policy.issue_policy!r}"
        )
    if run_policy.max_rounds < MIN_RUN_ROUNDS or run_policy.max_rounds > MAX_RUN_ROUNDS:
        raise ConfigError(
            f"Config key 'run.max_rounds' must be between {MIN_RUN_ROUNDS} and {MAX_RUN_ROUNDS}, got {run_policy.max_rounds!r}"
        )
    if any(not p.strip() for p in run_policy.protected_paths):
        raise ConfigError("run.protected_paths cannot contain empty entries")
    if run_policy.max_tokens is not None and run_policy.max_tokens < 1:
        raise ConfigError(f"Config key 'run.max_tokens' must be a positive integer or null, got {run_policy.max_tokens!r}")
    if run_policy.review_lane not in VALID_REVIEW_LANES:
        raise ConfigError(
            f"Config key 'run.review_lane' must be one of {', '.join(VALID_REVIEW_LANES)}, got {run_policy.review_lane!r}"
        )
    if run_policy.coder_retry_model and (
        run_policy.coder_retry_model.startswith("-") or any(c.isspace() for c in run_policy.coder_retry_model)
    ):
        raise ConfigError(
            f"Config key 'run.coder_retry_model' must be a model id without whitespace or a leading '-', got {run_policy.coder_retry_model!r}"
        )

    # Precedence: explicit ai_policy.trailer > explicit checks.block_ai_trailers > "notice".
    # Rendered configs set both keys, so the explicit trailer winning is what makes them round-trip.
    ai_policy: AiPolicyConfig = merged["ai_policy"]
    trailer_explicit = "trailer" in (raw.get("ai_policy") or {})
    if not trailer_explicit and "block_ai_trailers" in (raw.get("checks") or {}):
        ai_policy = replace(ai_policy, trailer="deny" if merged["checks"].block_ai_trailers else "allow")
    if ai_policy.trailer == "deny" and ai_policy.location == "commit_trailer":
        if trailer_explicit:
            raise ConfigError(
                "Config key 'ai_policy.trailer' (deny) conflicts with 'ai_policy.location' (commit_trailer): "
                "disclosure cannot be required in a trailer that is denied"
            )
        raise ConfigError(
            "Config key 'checks.block_ai_trailers' (true) conflicts with 'ai_policy.location' (commit_trailer): "
            "set 'ai_policy.trailer' to notice or allow, or change the location"
        )

    repro_verify: ReproVerifyConfig = merged["repro_verify"]
    for key in ("test_globs", "support_globs"):
        if any(not g.strip() for g in getattr(repro_verify, key)):
            raise ConfigError(f"Config key 'repro_verify.{key}' cannot contain empty entries")
    if repro_verify.timeout_sec <= 0:
        raise ConfigError(
            f"Config key 'repro_verify.timeout_sec' must be a positive integer, got {repro_verify.timeout_sec!r}"
        )

    return Config(
        profile=selected,
        budget=merged["budget"],
        checks=merged["checks"],
        verify=merged["verify"],
        run=run_policy,
        source_path=source_path,
        ai_policy=ai_policy,
        repro_verify=repro_verify,
        boundaries=build_boundary_rules(raw.get("boundaries")),
    )


def load_config(
    repo_root: str,
    *,
    base_ref: str | None = None,
    config_path: str | None = None,
    profile_override: str | None = None,
    no_config: bool = False,
) -> Config:
    """Load config safely: explicit `--config`, or `<base_ref>:.no-slop-pr.yml` (never untrusted PR tree)."""
    if no_config:
        return profile_defaults(profile_override or "oss-pr")
    if config_path:
        if not os.path.isfile(config_path):
            raise ConfigError(f"Config file not found: {config_path}")
        try:
            with open(config_path, "r", encoding="utf-8") as fh:
                text = fh.read()
        except OSError as exc:
            raise ConfigError(f"Unable to read config file {config_path}: {exc}") from exc
        return build_config(parse_minimal_yaml(text), profile_override=profile_override, source_path=config_path)
    if base_ref:
        base_text = read_file_at_ref(repo_root, base_ref, DEFAULT_CONFIG_FILENAME)
        if base_text is not None:
            return build_config(
                parse_minimal_yaml(base_text),
                profile_override=profile_override,
                source_path=f"{base_ref}:{DEFAULT_CONFIG_FILENAME}",
            )
    return profile_defaults(profile_override or "oss-pr")
