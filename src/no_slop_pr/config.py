"""Configuration, built-in profiles, and stdlib-only `.no-slop-pr.yml` parser."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
import re
from typing import Any

DEFAULT_CONFIG_FILENAME = ".no-slop-pr.yml"
VALID_PROFILES = ("oss-pr", "internal-dev")


class ConfigError(ValueError):
    """Raised when `.no-slop-pr.yml` or CLI configuration is invalid."""


@dataclass(frozen=True)
class BudgetConfig:
    max_prod_net_lines: int | None = 35
    max_prod_added_lines: int | None = 65
    max_test_net_lines: int | None = 90
    max_test_added_lines: int | None = 130
    allow_doc_changes: bool = False
    max_doc_files: int | None = 0
    require_prod_files: bool = True
    allow_binary_files: bool = False


@dataclass(frozen=True)
class ChecksConfig:
    block_weakened_tests: bool = True
    block_flaky_sleep_in_tests: bool = True
    block_secrets_and_paths: bool = True
    block_ai_trailers: bool = True
    allow_dirty_worktree: bool = False
    extra_blocked_patterns: tuple[str, ...] = ()
    ignore_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class VerifyConfig:
    require_distinct_reviewer_model: bool = True
    normalize_model_family: bool = False
    max_receipt_age_hours: float = 6.0
    max_niche_preconditions_without_issue: int = 1
    require_distinct_sessions: bool = True


@dataclass(frozen=True)
class Config:
    profile: str = "oss-pr"
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    checks: ChecksConfig = field(default_factory=ChecksConfig)
    verify: VerifyConfig = field(default_factory=VerifyConfig)
    source_path: str | None = None


_TOP_KEYS = frozenset({"profile", "budget", "checks", "verify"})
_SECTION_KEYS: dict[str, frozenset[str]] = {
    "budget": frozenset(
        {
            "max_prod_net_lines",
            "max_prod_added_lines",
            "max_test_net_lines",
            "max_test_added_lines",
            "allow_doc_changes",
            "max_doc_files",
            "require_prod_files",
            "allow_binary_files",
        }
    ),
    "checks": frozenset(
        {
            "block_weakened_tests",
            "block_flaky_sleep_in_tests",
            "block_secrets_and_paths",
            "block_ai_trailers",
            "allow_dirty_worktree",
            "extra_blocked_patterns",
            "ignore_paths",
        }
    ),
    "verify": frozenset(
        {
            "require_distinct_reviewer_model",
            "normalize_model_family",
            "max_receipt_age_hours",
            "max_niche_preconditions_without_issue",
            "require_distinct_sessions",
        }
    ),
}


def profile_defaults(profile: str) -> Config:
    """Return built-in defaults for a supported profile."""
    if profile == "oss-pr":
        return Config(
            profile="oss-pr",
            budget=BudgetConfig(
                max_prod_net_lines=35,
                max_prod_added_lines=65,
                max_test_net_lines=90,
                max_test_added_lines=130,
                allow_doc_changes=False,
                max_doc_files=0,
                require_prod_files=True,
                allow_binary_files=False,
            ),
            checks=ChecksConfig(),
            verify=VerifyConfig(),
        )
    if profile == "internal-dev":
        return Config(
            profile="internal-dev",
            budget=BudgetConfig(
                max_prod_net_lines=None,
                max_prod_added_lines=None,
                max_test_net_lines=None,
                max_test_added_lines=None,
                allow_doc_changes=True,
                max_doc_files=None,
                require_prod_files=False,
                allow_binary_files=False,
            ),
            checks=ChecksConfig(),
            verify=VerifyConfig(),
        )
    raise ConfigError(
        f"Unknown profile {profile!r}; expected one of: {', '.join(VALID_PROFILES)}"
    )


def render_config_yaml(profile: str = "oss-pr") -> str:
    """Render a clean `.no-slop-pr.yml` starter file for the requested profile."""
    cfg = profile_defaults(profile)

    def _fmt_opt_int(val: int | None) -> str:
        return "null" if val is None else str(val)

    def _fmt_bool(val: bool) -> str:
        return "true" if val else "false"

    lines = [
        "# Configuration for no-slop-pr (supported YAML subset: flat & 2-level maps + lists)",
        f"profile: {cfg.profile} # oss-pr | internal-dev",
        "",
        "budget:",
        f"  max_prod_net_lines: {_fmt_opt_int(cfg.budget.max_prod_net_lines)}",
        f"  max_prod_added_lines: {_fmt_opt_int(cfg.budget.max_prod_added_lines)}",
        f"  max_test_net_lines: {_fmt_opt_int(cfg.budget.max_test_net_lines)}",
        f"  max_test_added_lines: {_fmt_opt_int(cfg.budget.max_test_added_lines)}",
        f"  allow_doc_changes: {_fmt_bool(cfg.budget.allow_doc_changes)}",
        f"  require_prod_files: {_fmt_bool(cfg.budget.require_prod_files)}",
        "",
        "checks:",
        f"  block_weakened_tests: {_fmt_bool(cfg.checks.block_weakened_tests)}",
        f"  block_flaky_sleep_in_tests: {_fmt_bool(cfg.checks.block_flaky_sleep_in_tests)}",
        f"  block_secrets_and_paths: {_fmt_bool(cfg.checks.block_secrets_and_paths)}",
        f"  block_ai_trailers: {_fmt_bool(cfg.checks.block_ai_trailers)}",
        "  extra_blocked_patterns: []",
        "",
        "verify:",
        f"  require_distinct_reviewer_model: {_fmt_bool(cfg.verify.require_distinct_reviewer_model)}",
        f"  normalize_model_family: {_fmt_bool(cfg.verify.normalize_model_family)}",
        f"  max_receipt_age_hours: {int(cfg.verify.max_receipt_age_hours)}",
        f"  max_niche_preconditions_without_issue: {cfg.verify.max_niche_preconditions_without_issue}",
        "",
    ]
    return "\n".join(lines)


def _strip_inline_comment(text: str) -> str:
    """Strip `# ...` comments outside single or double quotes."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "#" and (idx == 0 or text[idx - 1].isspace()):
            return text[:idx].rstrip()
    return text.rstrip()


def _parse_scalar(raw: str, line_no: int) -> Any:
    """Parse a scalar value in the supported YAML subset."""
    val = raw.strip()
    if not val:
        return None
    if val in ("|", ">", "|-", ">-", "|+", ">+"):
        raise ConfigError(
            f"Line {line_no}: multi-line block scalars ({val}) are not supported in the minimal YAML subset"
        )
    if val.startswith(("&", "*")):
        raise ConfigError(
            f"Line {line_no}: YAML anchors/aliases ({val}) are not supported in the minimal YAML subset"
        )
    if val.startswith("{"):
        raise ConfigError(
            f"Line {line_no}: inline flow mappings are not supported in the minimal YAML subset"
        )
    if val.startswith("["):
        return _parse_inline_list(val, line_no)

    if (val.startswith('"') and not val.endswith('"')) or (
        val.startswith("'") and not val.endswith("'")
    ):
        raise ConfigError(f"Line {line_no}: unterminated quoted string")

    if len(val) >= 2 and val.startswith('"') and val.endswith('"'):
        inner = val[1:-1]
        out: list[str] = []
        i = 0
        while i < len(inner):
            ch = inner[i]
            if ch == "\\" and i + 1 < len(inner):
                nxt = inner[i + 1]
                escapes = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"'}
                if nxt in escapes:
                    out.append(escapes[nxt])
                else:
                    # Keep unrecognized escapes (such as regex `\b`, `\s`, `\d`) intact.
                    out.append("\\" + nxt)
                i += 2
            else:
                out.append(ch)
                i += 1
        return "".join(out)

    if len(val) >= 2 and val.startswith("'") and val.endswith("'"):
        return val[1:-1].replace("''", "'")

    lower = val.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
    if lower in ("null", "~"):
        return None

    if re.fullmatch(r"[+-]?\d+", val):
        return int(val)
    if re.fullmatch(r"[+-]?\d+\.\d+", val):
        return float(val)

    return val


def _parse_inline_list(raw: str, line_no: int) -> list[Any]:
    """Parse a flow list like `[]` or `["foo", 'bar', baz]`."""
    if not raw.endswith("]"):
        raise ConfigError(f"Line {line_no}: unterminated inline list")
    inner = raw[1:-1].strip()
    if not inner:
        return []
    items: list[Any] = []
    cur: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    for ch in inner:
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if in_double:
            cur.append(ch)
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            cur.append(ch)
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
            cur.append(ch)
        elif ch == "'":
            in_single = True
            cur.append(ch)
        elif ch in ("[", "{"):
            raise ConfigError(
                f"Line {line_no}: nested collections inside inline lists are not supported"
            )
        elif ch == ",":
            token = "".join(cur).strip()
            if not token:
                raise ConfigError(f"Line {line_no}: empty item in inline list")
            items.append(_parse_scalar(token, line_no))
            cur = []
        else:
            cur.append(ch)
    if in_single or in_double:
        raise ConfigError(f"Line {line_no}: unterminated quote in inline list")
    tail = "".join(cur).strip()
    if not tail:
        raise ConfigError(f"Line {line_no}: trailing comma in inline list")
    items.append(_parse_scalar(tail, line_no))
    return items


def _split_key_value(content: str, line_no: int) -> tuple[str, str]:
    """Split a `key: value` mapping line outside quotes."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(content):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == ":" and (idx + 1 == len(content) or content[idx + 1].isspace()):
            key = content[:idx].strip()
            val = content[idx + 1 :].strip()
            if not key or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", key):
                raise ConfigError(f"Line {line_no}: invalid key {key!r}")
            return key, val
    raise ConfigError(f"Line {line_no}: expected 'key: value' mapping")


def parse_minimal_yaml(text: str) -> dict[str, Any]:
    """Parse the documented `.no-slop-pr.yml` subset into a nested dict.

    Supported subset:
    - Top-level `key: value` scalars and section headers (`budget:`, `checks:`, `verify:`)
    - 2-level nested `key: value` entries (space-indented)
    - Inline lists (`[]`, `["a", "b"]`) and block lists (`- item`)
    - `#` comments, quoted strings, booleans, null, ints, floats
    """
    data: dict[str, Any] = {}
    current_section: str | None = None
    section_indent: int | None = None
    pending_list_key: tuple[str, str] | None = None
    pending_list_indent: int | None = None

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        if "\t" in raw_line[: len(raw_line) - len(raw_line.lstrip(" \t"))]:
            raise ConfigError(f"Line {line_no}: tabs are not allowed for indentation")

        cleaned = _strip_inline_comment(raw_line)
        if not cleaned.strip():
            continue

        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped = cleaned.lstrip(" ")

        if stripped.startswith("- ") or stripped == "-":
            if pending_list_key is None or pending_list_indent is None:
                raise ConfigError(f"Line {line_no}: unexpected list item without a parent list key")
            if indent < pending_list_indent:
                raise ConfigError(f"Line {line_no}: invalid indentation for list item")
            item_raw = stripped[1:].strip()
            if not item_raw:
                raise ConfigError(f"Line {line_no}: empty block list item is not supported")
            sec, key = pending_list_key
            data[sec][key].append(_parse_scalar(item_raw, line_no))
            continue

        # Any non-list line closes an active block list.
        pending_list_key = None
        pending_list_indent = None

        if indent == 0:
            current_section = None
            section_indent = None
            key, val_raw = _split_key_value(stripped, line_no)
            if key not in _TOP_KEYS:
                valid = ", ".join(sorted(_TOP_KEYS))
                raise ConfigError(
                    f"Line {line_no}: unknown top-level key {key!r} (valid keys: {valid})"
                )
            if key in _SECTION_KEYS:
                if val_raw:
                    raise ConfigError(
                        f"Line {line_no}: section {key!r} must be a mapping block, not {val_raw!r}"
                    )
                if key in data:
                    raise ConfigError(f"Line {line_no}: duplicate section {key!r}")
                data[key] = {}
                current_section = key
            else:
                if key in data:
                    raise ConfigError(f"Line {line_no}: duplicate key {key!r}")
                if not val_raw:
                    raise ConfigError(f"Line {line_no}: key {key!r} requires a value")
                data[key] = _parse_scalar(val_raw, line_no)
        else:
            if current_section is None:
                raise ConfigError(f"Line {line_no}: unexpected indentation outside a section")
            if section_indent is None:
                section_indent = indent
            elif indent != section_indent:
                raise ConfigError(
                    f"Line {line_no}: inconsistent indentation (expected {section_indent} spaces, got {indent}; nesting beyond 2 levels is not supported)"
                )
            key, val_raw = _split_key_value(stripped, line_no)
            valid_keys = _SECTION_KEYS[current_section]
            if key not in valid_keys:
                raise ConfigError(
                    f"Line {line_no}: unknown key {key!r} in section {current_section!r} "
                    f"(valid keys: {', '.join(sorted(valid_keys))})"
                )
            if key in data[current_section]:
                raise ConfigError(
                    f"Line {line_no}: duplicate key {key!r} in section {current_section!r}"
                )
            if not val_raw:
                # Could be a block list (e.g. `extra_blocked_patterns:\n  - ...`) or explicit null
                if key in ("extra_blocked_patterns", "ignore_paths"):
                    data[current_section][key] = []
                    pending_list_key = (current_section, key)
                    pending_list_indent = indent
                else:
                    data[current_section][key] = None
            else:
                data[current_section][key] = _parse_scalar(val_raw, line_no)

    return data


def _expect_bool(val: Any, name: str) -> bool:
    if not isinstance(val, bool):
        raise ConfigError(f"Config key {name!r} must be a boolean (true/false), got {val!r}")
    return val


def _expect_opt_nonneg_int(val: Any, name: str) -> int | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ConfigError(
            f"Config key {name!r} must be a non-negative integer or null, got {val!r}"
        )
    return val


def _expect_nonneg_int(val: Any, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ConfigError(
            f"Config key {name!r} must be a non-negative integer, got {val!r}"
        )
    return val


def _expect_pos_float(val: Any, name: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
        raise ConfigError(f"Config key {name!r} must be a positive number, got {val!r}")
    return float(val)


def _expect_str_list(val: Any, name: str) -> tuple[str, ...]:
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise ConfigError(f"Config key {name!r} must be a list of strings, got {val!r}")
    return tuple(val)


def build_config(
    raw: dict[str, Any],
    profile_override: str | None = None,
    source_path: str | None = None,
) -> Config:
    """Validate parsed YAML data and merge onto built-in profile defaults."""
    raw_profile = raw.get("profile")
    if raw_profile is not None and not isinstance(raw_profile, str):
        raise ConfigError(f"Config key 'profile' must be a string, got {raw_profile!r}")
    selected_profile = profile_override or raw_profile or "oss-pr"
    base = profile_defaults(selected_profile)

    b_raw = raw.get("budget") or {}
    c_raw = raw.get("checks") or {}
    v_raw = raw.get("verify") or {}

    allow_doc_changes = (
        _expect_bool(b_raw["allow_doc_changes"], "budget.allow_doc_changes")
        if "allow_doc_changes" in b_raw
        else base.budget.allow_doc_changes
    )
    if "max_doc_files" in b_raw:
        max_doc_files = _expect_opt_nonneg_int(b_raw["max_doc_files"], "budget.max_doc_files")
    elif "allow_doc_changes" in b_raw:
        max_doc_files = None if allow_doc_changes else 0
    else:
        max_doc_files = base.budget.max_doc_files

    budget = BudgetConfig(
        max_prod_net_lines=(
            _expect_opt_nonneg_int(b_raw["max_prod_net_lines"], "budget.max_prod_net_lines")
            if "max_prod_net_lines" in b_raw
            else base.budget.max_prod_net_lines
        ),
        max_prod_added_lines=(
            _expect_opt_nonneg_int(b_raw["max_prod_added_lines"], "budget.max_prod_added_lines")
            if "max_prod_added_lines" in b_raw
            else base.budget.max_prod_added_lines
        ),
        max_test_net_lines=(
            _expect_opt_nonneg_int(b_raw["max_test_net_lines"], "budget.max_test_net_lines")
            if "max_test_net_lines" in b_raw
            else base.budget.max_test_net_lines
        ),
        max_test_added_lines=(
            _expect_opt_nonneg_int(b_raw["max_test_added_lines"], "budget.max_test_added_lines")
            if "max_test_added_lines" in b_raw
            else base.budget.max_test_added_lines
        ),
        allow_doc_changes=allow_doc_changes,
        max_doc_files=max_doc_files,
        require_prod_files=(
            _expect_bool(b_raw["require_prod_files"], "budget.require_prod_files")
            if "require_prod_files" in b_raw
            else base.budget.require_prod_files
        ),
        allow_binary_files=(
            _expect_bool(b_raw["allow_binary_files"], "budget.allow_binary_files")
            if "allow_binary_files" in b_raw
            else base.budget.allow_binary_files
        ),
    )

    extra_patterns = (
        _expect_str_list(c_raw["extra_blocked_patterns"], "checks.extra_blocked_patterns")
        if "extra_blocked_patterns" in c_raw
        else base.checks.extra_blocked_patterns
    )
    for pat in extra_patterns:
        if not pat:
            raise ConfigError("Config key 'checks.extra_blocked_patterns' cannot contain empty patterns")
        try:
            re.compile(pat)
        except re.error as exc:
            raise ConfigError(
                f"Invalid regex in checks.extra_blocked_patterns ({pat!r}): {exc}"
            ) from exc

    ignore_paths = (
        _expect_str_list(c_raw["ignore_paths"], "checks.ignore_paths")
        if "ignore_paths" in c_raw
        else base.checks.ignore_paths
    )

    checks = ChecksConfig(
        block_weakened_tests=(
            _expect_bool(c_raw["block_weakened_tests"], "checks.block_weakened_tests")
            if "block_weakened_tests" in c_raw
            else base.checks.block_weakened_tests
        ),
        block_flaky_sleep_in_tests=(
            _expect_bool(
                c_raw["block_flaky_sleep_in_tests"], "checks.block_flaky_sleep_in_tests"
            )
            if "block_flaky_sleep_in_tests" in c_raw
            else base.checks.block_flaky_sleep_in_tests
        ),
        block_secrets_and_paths=(
            _expect_bool(c_raw["block_secrets_and_paths"], "checks.block_secrets_and_paths")
            if "block_secrets_and_paths" in c_raw
            else base.checks.block_secrets_and_paths
        ),
        block_ai_trailers=(
            _expect_bool(c_raw["block_ai_trailers"], "checks.block_ai_trailers")
            if "block_ai_trailers" in c_raw
            else base.checks.block_ai_trailers
        ),
        allow_dirty_worktree=(
            _expect_bool(c_raw["allow_dirty_worktree"], "checks.allow_dirty_worktree")
            if "allow_dirty_worktree" in c_raw
            else base.checks.allow_dirty_worktree
        ),
        extra_blocked_patterns=extra_patterns,
        ignore_paths=ignore_paths,
    )

    verify = VerifyConfig(
        require_distinct_reviewer_model=(
            _expect_bool(
                v_raw["require_distinct_reviewer_model"],
                "verify.require_distinct_reviewer_model",
            )
            if "require_distinct_reviewer_model" in v_raw
            else base.verify.require_distinct_reviewer_model
        ),
        normalize_model_family=(
            _expect_bool(v_raw["normalize_model_family"], "verify.normalize_model_family")
            if "normalize_model_family" in v_raw
            else base.verify.normalize_model_family
        ),
        max_receipt_age_hours=(
            _expect_pos_float(v_raw["max_receipt_age_hours"], "verify.max_receipt_age_hours")
            if "max_receipt_age_hours" in v_raw
            else base.verify.max_receipt_age_hours
        ),
        max_niche_preconditions_without_issue=(
            _expect_nonneg_int(
                v_raw["max_niche_preconditions_without_issue"],
                "verify.max_niche_preconditions_without_issue",
            )
            if "max_niche_preconditions_without_issue" in v_raw
            else base.verify.max_niche_preconditions_without_issue
        ),
        require_distinct_sessions=(
            _expect_bool(
                v_raw["require_distinct_sessions"], "verify.require_distinct_sessions"
            )
            if "require_distinct_sessions" in v_raw
            else base.verify.require_distinct_sessions
        ),
    )

    return Config(
        profile=selected_profile,
        budget=budget,
        checks=checks,
        verify=verify,
        source_path=source_path,
    )


def load_config(
    repo_root: str,
    config_path: str | None = None,
    profile_override: str | None = None,
    no_config: bool = False,
) -> Config:
    """Load config from an explicit file, `<repo_root>/.no-slop-pr.yml`, or defaults."""
    if no_config:
        return profile_defaults(profile_override or "oss-pr")

    target: str | None = None
    if config_path:
        if not os.path.isfile(config_path):
            raise ConfigError(f"Config file not found: {config_path}")
        target = config_path
    else:
        candidate = os.path.join(repo_root, DEFAULT_CONFIG_FILENAME)
        if os.path.isfile(candidate):
            target = candidate

    if target is None:
        return profile_defaults(profile_override or "oss-pr")

    try:
        with open(target, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError as exc:
        raise ConfigError(f"Unable to read config file {target}: {exc}") from exc

    parsed = parse_minimal_yaml(text)
    return build_config(parsed, profile_override=profile_override, source_path=target)
