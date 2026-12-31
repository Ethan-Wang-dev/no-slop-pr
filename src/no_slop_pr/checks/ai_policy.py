"""AI policy evaluation: attribution trailers, disclosure, and policy pointers."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
import re
from typing import Any

from no_slop_pr.config import AiPolicyConfig
from no_slop_pr.git_ops import get_commit_trailers, list_files_at_ref, read_file_at_ref
from no_slop_pr.models import Finding, err, notice, warn

MAX_POINTERS = 20

FORBIDDEN_TRAILER_MESSAGE = (
    "AI attribution trailer is forbidden by repository policy (ai_policy.trailer: deny)"
)
CONTRIBUTION_FORBIDDEN_MESSAGE = (
    "AI-assisted contributions are forbidden by repository policy "
    "(ai_policy.contribution: forbidden); do not submit this contribution"
)

# --------------------------------------------------------------------------
# AI attribution detection
# --------------------------------------------------------------------------

_AI_ONLY_KEYS = frozenset({"ai-assisted-by", "ai-tool", "ai-model", "ai-agent"})
_TOOL_KEYS = frozenset({"generated-by", "generated-with", "assisted-by"})

# Service mailboxes only: human employees also commit from these vendor domains.
_AI_EMAIL_RE = re.compile(
    r"no-?reply@(?:anthropic\.com|openai\.com|cursor\.(?:com|sh)|codeium\.com"
    r"|all-hands\.dev|aider\.chat|cognition\.ai)"
    r"|claude@anthropic\.com|codex@openai\.com|cursoragent@cursor\.(?:com|sh)"
    r"|openhands@all-hands\.dev|aider@aider\.chat|devin@cognition\.ai|copilot@github\.com"
)
_NEGATIVE_TRAILER_VALUES = frozenset({"none", "na", "no", "false"})
_AI_GITHUB_EMAIL_RE = re.compile(
    r"(?:\d+\+)?"
    r"(?:copilot(?:-swe-agent)?|claude|devin(?:-ai(?:-integration)?)?|codex"
    r"|chatgpt-codex-connector|swe-agent|openhands(?:-agent)?|coderabbit(?:ai)?"
    r"|gemini-code-assist)"
    r"(?:\[bot\])?@users\.noreply\.github\.com",
    re.IGNORECASE,
)

# Claude, Devin and Cline are also human names, so they need a product qualifier here.
_PRODUCT = (
    r"(?:claude[ -]?(?:code|ai|bot|agent|opus|sonnet|haiku|fable)"
    r"|claude[ -]v?\d[\w.]*|claude\[bot\]"
    r"|(?:devin|cline)[ -](?:ai|bot|agent)"
    r"|(?:github[ -])?copilot|cursor|codex|gemini|windsurf|antigravity"
    r"|roo[ -]?code|openhands|swe-agent|aider"
    r"|qwen[\w.-]*|deepseek[\w.-]*|chatgpt[\w.-]*|gpt-\d[\w.-]*)"
)
_WORD_END = r"(?![^\W_])"
_PRODUCT_RE = re.compile(rf"(?<!\w){_PRODUCT}{_WORD_END}", re.IGNORECASE)
_BARE_NAME_RE = re.compile(r"\b(?:claude|devin|cline)\b", re.IGNORECASE)
_GENERIC_AI_RE = re.compile(r"\b(?:AI|LLM)\b")  # case-sensitive: "Ai" is a given name
_IDENTITY_RE = re.compile(r"(?P<name>[^<>]*)(?:<(?P<email>[^<>]*)>)?")

_DRAFT_TRAILER_RE = re.compile(
    r"^[\s>*_`-]*(?P<key>[A-Za-z][A-Za-z-]*)[*_`]*\s*:[*_`]*\s*(?P<value>\S.*)$"
)
_FOOTER_RE = re.compile(
    r"^[\W_]*"
    r"(?:this\s+(?:pr|pull\s+request|commit|change|patch|code)\s+(?:was|is)\s+)?"
    r"(?:co-?authored|generated|created|written|authored|made|built|coded|assisted|produced)"
    r"\s+(?:by|with|using|via)\s+(?:the\s+|an?\s+)?[\[*_`\"']*"
    r"(?:(?:openai|anthropic|google)(?:'s)?\s+)?"
    rf"(?:{_PRODUCT}|claude|devin|cline|openai|anthropic|ai|llm){_WORD_END}"
    r"(?P<tail>.*)$",
    re.IGNORECASE,
)
_ROBOT = r"^\s*(?:(?:<!--|[-+*>_~`\[\(])\s*)*🤖"
_VENDOR = r"(?:(?:openai|anthropic|google|github)(?:'s)?\s+)?"
_AI_NAME = rf"(?:{_PRODUCT}|claude|devin|cline|openai|anthropic|ai|llm){_WORD_END}"
_ROBOT_FOOTER_RE = re.compile(
    rf"{_ROBOT}.*?\b"
    r"(?:co-?authored|generated|created|written|authored|made|built|coded|assisted|produced"
    r"|powered)(?:\s+\w+ly)?\s+(?:by|with|using|via)\s+"
    r"(?:the\s+(?:help\s+of\s+)?|an?\s+)?[\[*_`\"'(]*"
    rf"{_VENDOR}{_AI_NAME}",
    re.IGNORECASE,
)
_ROBOT_BADGE_RE = re.compile(
    rf"{_ROBOT}[\W_]*{_VENDOR}{_AI_NAME}(?P<tail>.*)$",
    re.IGNORECASE,
)
_FOOTER_LINK_RE = re.compile(r"\([^()]*\)|<[^<>]*>|https?://\S+")
_FOOTER_SUFFIXES = frozenset(
    "ai agent agents assistant bot cli code coder editor ide model pro "
    "opus sonnet haiku fable turbo mini preview flash".split()
)
_BADGE_WORDS = _FOOTER_SUFFIXES | {
    "generated",
    "assisted",
    "authored",
    "written",
    "created",
    "pr",
}
_FOOTER_CONNECTORS = frozenset({"and", "by", "for", "on", "using", "via", "with"})
_VERSION_WORD_RE = re.compile(r"v?\d\w*")


def _only_words(tail: str, allowed: frozenset[str]) -> bool:
    """Return whether a footer tail has only links, versions, and allowed words."""
    words = re.findall(r"[^\W_]+", _FOOTER_LINK_RE.sub(" ", tail))
    return all(w.casefold() in allowed or _VERSION_WORD_RE.fullmatch(w) for w in words)


def _is_robot_footer(line: str) -> bool:
    if _ROBOT_FOOTER_RE.match(line):
        return True
    badge = _ROBOT_BADGE_RE.match(line)
    return badge is not None and _only_words(badge["tail"], _BADGE_WORDS)


def _is_ai_identity(value: str) -> bool:
    """Classify a ``Name <email>`` value without matching human first names."""
    match = _IDENTITY_RE.match(value)
    if match is None:
        return False
    name = match["name"].strip(" \t\"'`*_")
    email = (match["email"] or "").strip().lower()
    if not email and re.fullmatch(r"\S+@\S+", name):
        name, email = "", name.lower()
    if _AI_EMAIL_RE.fullmatch(email) or _AI_GITHUB_EMAIL_RE.fullmatch(email):
        return True
    if _PRODUCT_RE.search(name):
        return True
    return not email and name.casefold() in {"claude", "devin", "cline"}


def is_ai_trailer(key: str, value: str) -> bool:
    """Return whether one parsed trailer attributes work to an AI tool."""
    key = key.strip().lower()
    value = value.strip()
    if not value:
        return False
    if re.sub(r"[\W_]+", "", value).casefold() in _NEGATIVE_TRAILER_VALUES:
        return False
    if key in _AI_ONLY_KEYS:
        return True
    if key == "co-authored-by":
        return _is_ai_identity(value)
    if key in _TOOL_KEYS:
        if _is_ai_identity(value) or _GENERIC_AI_RE.search(value):
            return True
        # "Assisted-by" may credit a person, so a bare name is not enough there.
        return key != "assisted-by" and _BARE_NAME_RE.search(value) is not None
    return False


def detect_ai_trailers(
    commits: Iterable[tuple[str, list[tuple[str, str]]]],
) -> list[str]:
    """Return the SHAs of commits carrying at least one AI attribution trailer."""
    return [
        sha
        for sha, trailers in commits
        if any(is_ai_trailer(key, value) for key, value in trailers)
    ]


def scan_draft_ai_footer(line: str) -> str | None:
    """Return a label when a draft line is an AI trailer or footer, else ``None``."""
    trailer = _DRAFT_TRAILER_RE.match(line)
    if trailer and is_ai_trailer(trailer["key"], trailer["value"].strip(" \t`*_")):
        return "AI attribution trailer"
    footer = _FOOTER_RE.match(line)
    if footer is not None:
        # Prose such as "Created by cursor drag" continues with an unrelated word.
        tail = _FOOTER_LINK_RE.sub(" ", footer["tail"]).lower()
        for word in re.findall(r"[^\W_]+", tail):
            if word in _FOOTER_CONNECTORS:
                break
            if word not in _FOOTER_SUFFIXES and not _VERSION_WORD_RE.fullmatch(word):
                return None
        return "AI attribution footer"
    if _is_robot_footer(line):
        return "AI attribution footer"
    return None


# --------------------------------------------------------------------------
# Disclosure parsing
# --------------------------------------------------------------------------

_COMMENT_RE = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
# Everything except the characters str.splitlines() breaks on.
_NON_BREAK_RE = re.compile(r"[^\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")
_ATX_RE = re.compile(r" {0,3}(?P<hashes>#{1,6})(?:\s|$)")
_RULE_RE = re.compile(r"\s*(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})")
_LIST_ITEM_RE = re.compile(r"(?P<indent>\s*)(?:[-*+]|\d+[.)])\s")
_BOLD_HEADER_RE = re.compile(
    r"\s*(?:\*\*|__)[^*_]+(?::\s*(?:\*\*|__)|(?:\*\*|__)\s*(?::|$))"
)
_CHECKBOX_RE = re.compile(
    r"(?:[-*+]|\d+[.)])\s*\[(?P<state>[ xX]?)\]\s*(?P<text>.*)$"
)
_BULLETS_RE = re.compile(r"^(?:[-*+>]\s+)+")
_ANGLE_PLACEHOLDER_RE = re.compile(r"<(?!https?://)[^<>]*>")
_PLACEHOLDERS = frozenset(
    {
        "todo",
        "tbd",
        "tba",
        "no response",
        "fill in",
        "fill me in",
        "describe here",
        "replace me",
        "insert text",
        "insert text here",
    }
)
_NEGATIVE_VALUES = frozenset({"none", "n/a", "na", "no"})


@dataclass(frozen=True)
class _Section:
    start: int  # 0-based, inclusive
    end: int  # 0-based, exclusive
    content: str


def strip_html_comments(text: str) -> str:
    """Blank out HTML comments, keeping line count; unclosed ones run to EOF."""
    return _COMMENT_RE.sub(lambda m: _NON_BREAK_RE.sub(" ", m.group()), text)


def _heading_end(lines: list[str], start: int, level: int) -> int:
    for index in range(start, len(lines)):
        heading = _ATX_RE.match(lines[index])
        if heading and len(heading["hashes"]) <= level:
            return index
    return len(lines)


def _block_end(
    lines: list[str], start: int, *, item_indent: int | None, stop_at_blank: bool
) -> int:
    for index in range(start, len(lines)):
        line = lines[index]
        if _ATX_RE.match(line) or _RULE_RE.fullmatch(line):
            return index
        if stop_at_blank and not line.strip():
            return index
        if item_indent is not None:
            item = _LIST_ITEM_RE.match(line)
            if item and len(item["indent"]) <= item_indent:
                return index
        if not lines[index - 1].strip() and _BOLD_HEADER_RE.match(line):
            return index
    return len(lines)


def _iter_sections(text: str, marker: str) -> Iterator[_Section]:
    words = marker.split()
    if not words:
        return
    name = r"\s+".join(re.escape(word) for word in words)
    bold = r"(?:\*\*|__)?"
    title = rf"{bold}{name}{bold}"
    inline = rf"\s*[:\-—–]{bold}(?P<inline>.*)"
    heading_re = re.compile(
        rf"\s*(?P<hashes>#{{1,6}})\s+{title}(?:{inline}|\s*#*\s*)", re.IGNORECASE
    )
    checkbox_re = re.compile(
        rf"(?P<indent>\s*)[-*+]\s*\[(?P<box>[ xX]?)\]\s*{title}(?:{inline}|\s*)",
        re.IGNORECASE,
    )
    label_re = re.compile(
        rf"(?P<indent>\s*)(?P<bullet>[-*+>]\s+)?{title}(?:{inline}|\s*)",
        re.IGNORECASE,
    )

    lines = strip_html_comments(text).splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        if match := heading_re.fullmatch(line):
            first = match["inline"] or ""
            end = _heading_end(lines, index + 1, len(match["hashes"]))
        elif match := checkbox_re.fullmatch(line):
            first = f"- [{match['box'] or ' '}] {match['inline'] or ''}"
            end = _block_end(
                lines, index + 1, item_indent=len(match["indent"]), stop_at_blank=True
            )
        elif match := label_re.fullmatch(line):
            first = match["inline"] or ""
            is_item = (match["bullet"] or "").strip() in ("-", "*", "+")
            end = _block_end(
                lines,
                index + 1,
                item_indent=len(match["indent"]) if is_item else None,
                stop_at_blank=bool(first.strip()),
            )
        else:
            index += 1
            continue
        yield _Section(index, end, "\n".join([first, *lines[index + 1 : end]]))
        index = end


def find_disclosure_span(text: str, marker: str) -> tuple[int, int] | None:
    """Return the first section as 0-based ``(start, end)`` lines, end exclusive."""
    for section in _iter_sections(text, marker):
        return section.start, section.end
    return None


def _is_tool_footer(line: str) -> bool:
    """Return whether a line is an auto-appended tool footer, not a written answer."""
    line = line.strip()
    if _CHECKBOX_RE.match(line):
        return False
    trailer = _DRAFT_TRAILER_RE.match(line)
    if trailer and trailer["key"].lower() == "co-authored-by":
        return is_ai_trailer(trailer["key"], trailer["value"].strip(" \t`*_"))
    badge = _ROBOT_BADGE_RE.match(line)
    if badge and _only_words(badge["tail"], _BADGE_WORDS):
        return True
    footer = _FOOTER_RE.match(line)
    return (
        footer is not None
        and ("🤖" in line or "://" in line)
        and _only_words(footer["tail"], _FOOTER_SUFFIXES)
    )


def mask_disclosure_section(text: str, marker: str) -> set[int]:
    """Return the 1-based line numbers belonging to disclosure sections."""
    masked = {
        number
        for section in _iter_sections(text, marker)
        for number in range(section.start + 1, section.end + 1)
    }
    return masked - {
        number
        for number, line in enumerate(text.splitlines(), start=1)
        if _is_tool_footer(line)
    }


def _is_placeholder(text: str, ai_used_known: bool) -> bool:
    value = _BULLETS_RE.sub("", text.strip()).strip(" \t*_`\"'")
    if _ANGLE_PLACEHOLDER_RE.fullmatch(value):
        return True
    value = " ".join(value.strip("[]()").rstrip(" .!?:;,…*_").split()).casefold()
    if not any(char.isalnum() for char in value):
        return True
    return value in _PLACEHOLDERS or (ai_used_known and value in _NEGATIVE_VALUES)


def is_disclosure_empty(content: str, ai_used_known: bool) -> bool:
    """Return whether disclosure content has no checked box or meaningful text.

    ``None``/``N/A``/``No`` is a valid answer unless AI use is known.
    """
    for raw in strip_html_comments(content).splitlines():
        line = raw.strip()
        if not line or _ATX_RE.match(line) or _is_tool_footer(line):
            continue
        checkbox = _CHECKBOX_RE.match(line)
        if checkbox is None:
            if not _is_placeholder(line, ai_used_known):
                return False
            continue
        if not checkbox["state"].strip():
            continue
        text = checkbox["text"].strip()
        # A checked marker without further text is itself the answer.
        if not text or not _is_placeholder(text, ai_used_known):
            return False
    return True


def marker_to_trailer_key(marker: str) -> str:
    """Convert a disclosure marker to a git trailer key."""
    return re.sub(r"[^A-Za-z0-9]+", "-", marker).strip("-")


def _body_has_disclosure(text: str, marker: str, ai_used_known: bool) -> bool:
    return any(
        not is_disclosure_empty(section.content, ai_used_known)
        for section in _iter_sections(text, marker)
    )


def _trailers_have_disclosure(
    commits: Iterable[tuple[str, list[tuple[str, str]]]],
    marker: str,
    ai_used_known: bool,
) -> bool:
    wanted = marker_to_trailer_key(marker).lower()
    return bool(wanted) and any(
        key.lower() == wanted and not is_disclosure_empty(value, ai_used_known)
        for _, trailers in commits
        for key, value in trailers
    )


# --------------------------------------------------------------------------
# Base-ref policy pointers
# --------------------------------------------------------------------------

_POLICY_DIRS = frozenset({"", ".github", "docs"})
_POLICY_PREFIXES = ("contributing", "ai_policy", "pull_request_template")
_POLICY_KEYWORD_RE = re.compile(
    r"\b(?:ai|llm|copilot|chatgpt|claude|codex|gemini)\b"
    r"|artificial intelligence|machine[- ]generated|ai[- ]generated|ai[- ]assisted"
    r"|disclosure|co-authored-by",
    re.IGNORECASE,
)


def _is_policy_file(path: str) -> bool:
    directory, _, name = path.lower().rpartition("/")
    if directory == ".github/pull_request_template":
        return True
    return directory in _POLICY_DIRS and name.startswith(_POLICY_PREFIXES)


def find_policy_pointers(repo_root: str, base_ref: str) -> list[tuple[str, int]]:
    """Locate possible AI policy clauses on the base ref, without their text."""
    pointers: list[tuple[str, int]] = []
    for path in list_files_at_ref(repo_root, base_ref):
        if not _is_policy_file(path):
            continue
        text = read_file_at_ref(repo_root, base_ref, path)
        for number, line in enumerate((text or "").splitlines(), start=1):
            if _POLICY_KEYWORD_RE.search(line):
                pointers.append((path, number))
                if len(pointers) == MAX_POINTERS:
                    return pointers
    return pointers


# --------------------------------------------------------------------------
# Evaluation
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class AiPolicyOutcome:
    ai_used: bool | None
    findings: list[Finding]
    summary: dict[str, Any]
    has_ai_trailer: bool
    disclosure_status: str
    disclosure_location: str | None
    pointers: list[str]


def _evaluate_disclosure(
    findings: list[Finding],
    policy: AiPolicyConfig,
    commits: list[tuple[str, list[tuple[str, str]]]],
    ai_used: bool | None,
    pr_body: str | None,
    blocking: bool,
) -> tuple[str, str | None]:
    """Append disclosure findings and return ``(status, found_in)``."""
    if policy.disclosure == "if_used" and ai_used is None:
        return "unknown_use", None
    if policy.disclosure != "always" and not (
        policy.disclosure == "if_used" and ai_used is True
    ):
        return "not_required", None

    known = ai_used is True
    body_allowed = policy.location in ("either", "pr_body")
    trailer_allowed = policy.location in ("either", "commit_trailer")

    found_in: str | None = None
    if (
        body_allowed
        and pr_body is not None
        and _body_has_disclosure(pr_body, policy.marker, known)
    ):
        found_in = "pr_body"
    elif trailer_allowed and _trailers_have_disclosure(commits, policy.marker, known):
        found_in = "commit_trailer"

    if found_in is not None:
        notice(findings, "AI_DISCLOSURE_FOUND", f"disclosure found in {found_in}")
        return "found", found_in

    if body_allowed and pr_body is None:
        warn(
            findings,
            "AI_DISCLOSURE_UNVERIFIED",
            f"required disclosure '{policy.marker}' could not be verified: "
            "no PR body was supplied (use --pr-body-file)",
        )
        return "unverified", None

    report = err if blocking else warn
    report(
        findings,
        "AI_DISCLOSURE_MISSING",
        f"required disclosure '{policy.marker}' is missing or empty "
        f"(ai_policy.location: {policy.location})",
    )
    return "missing", None


def evaluate(
    repo_root: str,
    base_ref: str,
    head_ref: str,
    policy: AiPolicyConfig,
    *,
    ai_used: bool | None = None,
    pr_body: str | None = None,
    disclosure_blocking: bool = True,
) -> AiPolicyOutcome:
    """Evaluate the repository AI policy for ``base_ref..head_ref``."""
    findings: list[Finding] = []
    commits = get_commit_trailers(repo_root, base_ref, head_ref)
    ai_commits = detect_ai_trailers(commits)
    has_ai_trailer = bool(ai_commits)
    effective = True if has_ai_trailer else ai_used

    if ai_used is False and has_ai_trailer:
        warn(
            findings,
            "AI_USE_CONTRADICTION",
            "--ai-used no conflicts with detected AI trailer; treating AI use as true",
        )

    if policy.trailer == "deny":
        for sha in ai_commits:
            err(
                findings,
                "FORBIDDEN_AI_TRAILER",
                FORBIDDEN_TRAILER_MESSAGE,
                f"commit:{sha[:8]}",
            )
    elif (
        policy.trailer == "notice"
        and policy.contribution == "unspecified"
        and policy.disclosure == "unspecified"
    ):
        for sha in ai_commits:
            warn(
                findings,
                "AI_TRAILER_PRESENT",
                f"AI attribution trailer detected in commit {sha[:8]}; "
                "to enforce blocking set ai_policy.trailer: deny",
                f"commit:{sha[:8]}",
            )

    if policy.contribution == "forbidden" and effective is True:
        err(findings, "AI_CONTRIBUTION_FORBIDDEN", CONTRIBUTION_FORBIDDEN_MESSAGE)

    status, found_in = _evaluate_disclosure(
        findings, policy, commits, effective, pr_body, disclosure_blocking
    )

    pointers: list[str] = []
    if effective is True or policy != AiPolicyConfig():
        for path, line in find_policy_pointers(repo_root, base_ref):
            pointers.append(f"{path}:{line}")
            notice(
                findings,
                "AI_POLICY_POINTER",
                f"Potential AI policy clause at {path}:{line} "
                "(base ref; inspect manually)",
                path,
                line,
            )

    summary: dict[str, Any] = {
        "ai_used": effective,
        "ai_used_arg": ai_used,
        "has_ai_trailer": has_ai_trailer,
        "trailer_policy": policy.trailer,
        "contribution": policy.contribution,
        "disclosure": policy.disclosure,
        "disclosure_location_policy": policy.location,
        "disclosure_status": status,
        "disclosure_found_in": found_in,
        "description": policy.description,
        "pointers": pointers,
    }
    return AiPolicyOutcome(
        ai_used=effective,
        findings=findings,
        summary=summary,
        has_ai_trailer=has_ai_trailer,
        disclosure_status=status,
        disclosure_location=found_in,
        pointers=pointers,
    )
