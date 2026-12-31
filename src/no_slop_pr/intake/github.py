"""Safe GitHub Issue intake and trusted local repository contract loader (Layer 1)."""

from __future__ import annotations

import json
import os
import re
from typing import Any, Callable
import urllib.error
import urllib.request

from no_slop_pr.git_ops import is_inside_repo
from no_slop_pr.intake.sanitize import sanitize_untrusted_text
from no_slop_pr.models import IntakeError, TaskBrief

_GITHUB_ISSUE_URL_RE = re.compile(
    r"^https://github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/issues/([1-9]\d*)$",
    re.ASCII,
)
_REPO_CONTRACT_CANDIDATES: tuple[tuple[str, ...], ...] = (
    ("CONTRIBUTING.md", ".github/CONTRIBUTING.md"),
    ("AGENTS.md",),
    (".github/pull_request_template.md", ".github/PULL_REQUEST_TEMPLATE.md"),
)

DEFAULT_MAX_COMMENTS = 20
DEFAULT_MAX_BODY_CHARS = 16_000
DEFAULT_MAX_COMMENT_CHARS = 2_000
DEFAULT_MAX_TOTAL_ISSUE_CHARS = 32_000
DEFAULT_MAX_CONTRACT_FILE_CHARS = 3_000
DEFAULT_MAX_TOTAL_CONTRACT_CHARS = 8_000
MAINTAINER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})

JsonFetcher = Callable[[str, dict[str, str]], Any]


def parse_github_issue_url(url: str) -> tuple[str, str, int]:
    """Strictly parse `https://github.com/<owner>/<repo>/issues/<number>`."""
    cleaned = url.strip()
    m = _GITHUB_ISSUE_URL_RE.fullmatch(cleaned)
    if not m:
        raise IntakeError(
            f"Invalid GitHub issue URL {url!r}: expected https://github.com/<owner>/<repo>/issues/<number>"
        )
    owner, repo, num_str = m.group(1), m.group(2), m.group(3)
    if owner in (".", "..") or repo in (".", "..") or ".." in owner or ".." in repo:
        raise IntakeError(f"Invalid GitHub issue URL {url!r}: unsafe owner/repo segment")
    return owner, repo, int(num_str)


def read_repo_contracts(
    repo_root: str,
    *,
    max_file_chars: int = DEFAULT_MAX_CONTRACT_FILE_CHARS,
    max_total_chars: int = DEFAULT_MAX_TOTAL_CONTRACT_CHARS,
) -> dict[str, str]:
    """Read trusted local repo guidance files strictly inside `repo_root`, separate from untrusted issues."""
    real_root = os.path.realpath(repo_root)
    contracts: dict[str, str] = {}
    remaining = max_total_chars
    for candidates in _REPO_CONTRACT_CANDIDATES:
        if remaining <= 0:
            break
        for rel in candidates:
            full = os.path.join(real_root, rel)
            if not os.path.isfile(full):
                continue
            if not is_inside_repo(real_root, os.path.realpath(full)):
                continue
            cap = min(max_file_chars, remaining)
            try:
                with open(full, "r", encoding="utf-8", errors="replace") as fh:
                    raw = fh.read(cap + 1)
            except OSError:
                continue
            truncated = len(raw) > cap
            body = raw[:cap].replace("\r\n", "\n").replace("\r", "\n").rstrip()
            if truncated:
                body += f"\n[{rel} truncated at {cap} chars]"
            if body:
                contracts[rel] = body
                remaining -= len(raw[:cap])
            break
    return contracts


def _default_json_fetcher(timeout: int) -> JsonFetcher:
    def _fetch(api_url: str, headers: dict[str, str]) -> Any:
        req = urllib.request.Request(api_url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise IntakeError(f"GitHub API request failed (HTTP {exc.code}) for {api_url}") from None
        except urllib.error.URLError as exc:
            raise IntakeError(f"GitHub API network error for {api_url}: {exc.reason}") from None
        except OSError as exc:
            raise IntakeError(f"GitHub API I/O error for {api_url}: {exc}") from None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise IntakeError(f"GitHub API returned invalid JSON for {api_url}: {exc}") from None

    return _fetch


def _truncate(text: str, cap: int, label: str) -> str:
    if len(text) <= cap:
        return text
    return f"{text[:cap].rstrip()}\n[{label} truncated at {cap} chars]"


def fetch_github_issue(
    url: str,
    *,
    repo_root: str | None = None,
    fetcher: JsonFetcher | None = None,
    max_comments: int = DEFAULT_MAX_COMMENTS,
    max_body_chars: int = DEFAULT_MAX_BODY_CHARS,
    max_comment_chars: int = DEFAULT_MAX_COMMENT_CHARS,
    max_total_chars: int = DEFAULT_MAX_TOTAL_ISSUE_CHARS,
    timeout: int = 20,
) -> TaskBrief:
    """Fetch and sanitize a GitHub Issue into an unconditionally untrusted `TaskBrief`."""
    owner, repo, number = parse_github_issue_url(url)
    canonical_url = f"https://github.com/{owner}/{repo}/issues/{number}"

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "no-slop-pr",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    fetch = fetcher or _default_json_fetcher(timeout)
    issue_api = f"https://api.github.com/repos/{owner}/{repo}/issues/{number}"
    issue_data = fetch(issue_api, headers)
    if not isinstance(issue_data, dict):
        raise IntakeError(f"GitHub API returned unexpected payload for {canonical_url}")
    if "pull_request" in issue_data:
        raise IntakeError(f"URL {canonical_url} points to a pull request, not a GitHub issue")

    raw_title = issue_data.get("title")
    if not isinstance(raw_title, str) or not raw_title.strip():
        raise IntakeError(f"GitHub issue {canonical_url} has an empty or missing title")
    raw_body = issue_data.get("body")
    body_text = raw_body if isinstance(raw_body, str) else ""

    all_notes: list[str] = []
    clean_title, t_notes = sanitize_untrusted_text(raw_title.strip())
    clean_title = clean_title.strip()
    all_notes.extend(f"title: {n}" for n in t_notes)
    clean_body, b_notes = sanitize_untrusted_text(body_text)
    all_notes.extend(f"body: {n}" for n in b_notes)
    clean_body = _truncate(clean_body.strip(), max_body_chars, "issue body")

    raw_issue_assoc = issue_data.get("author_association")
    issue_assoc = raw_issue_assoc.strip().upper() if isinstance(raw_issue_assoc, str) and raw_issue_assoc.strip() else "NONE"
    comment_assocs: list[str] = []

    comments_count = issue_data.get("comments", 0)
    rendered_comments: list[str] = []
    fetched_count = 0
    if isinstance(comments_count, int) and not isinstance(comments_count, bool) and comments_count > 0 and max_comments > 0:
        page_size = min(max_comments, 100)
        last_page = max(1, (comments_count + page_size - 1) // page_size)
        if last_page == 1:
            comments_api = f"{issue_api}/comments?per_page={page_size}"
            raw_comments = fetch(comments_api, headers)
            if not isinstance(raw_comments, list):
                raise IntakeError(f"GitHub API returned unexpected comments payload for {canonical_url}")
            selected_comments = raw_comments[:max_comments]
        else:
            last_api = f"{issue_api}/comments?per_page={page_size}&page={last_page}"
            raw_last = fetch(last_api, headers)
            if not isinstance(raw_last, list):
                raise IntakeError(f"GitHub API returned unexpected comments payload for {canonical_url}")
            if len(raw_last) < max_comments:
                prev_api = f"{issue_api}/comments?per_page={page_size}&page={last_page - 1}"
                raw_prev = fetch(prev_api, headers)
                if not isinstance(raw_prev, list):
                    raise IntakeError(f"GitHub API returned unexpected comments payload for {canonical_url}")
                selected_comments = (raw_prev + raw_last)[-max_comments:]
            else:
                selected_comments = raw_last[:max_comments]
        for idx, item in enumerate(selected_comments, start=1):
            if not isinstance(item, dict):
                continue
            raw_c_assoc = item.get("author_association")
            c_assoc = raw_c_assoc.strip().upper() if isinstance(raw_c_assoc, str) and raw_c_assoc.strip() else "NONE"
            comment_assocs.append(c_assoc)
            c_user = item.get("user")
            c_author = c_user.get("login") if isinstance(c_user, dict) and isinstance(c_user.get("login"), str) else "unknown"
            c_body_raw = item.get("body")
            if not isinstance(c_body_raw, str) or not c_body_raw.strip():
                continue
            c_body, c_notes = sanitize_untrusted_text(c_body_raw.strip())
            all_notes.extend(f"comment#{idx}: {n}" for n in c_notes)
            c_body = _truncate(c_body, max_comment_chars, f"comment #{idx}")
            c_at = item.get("created_at") if isinstance(item.get("created_at"), str) else ""
            header = f"### Comment {idx} by @{c_author} ({c_assoc}" + (f", {c_at})" if c_at else ")")
            rendered_comments.append(f"{header}\n{c_body}")
            fetched_count += 1

    maintainer_endorsed = issue_assoc in MAINTAINER_ASSOCIATIONS or any(
        assoc in MAINTAINER_ASSOCIATIONS for assoc in comment_assocs
    )

    parts = [clean_body or "(empty issue body)"]
    if rendered_comments:
        parts.append("## Recent Comments\n\n" + "\n\n".join(rendered_comments))
    full_body = _truncate("\n\n".join(parts), max_total_chars, "issue thread")

    user_obj = issue_data.get("user")
    issue_author = user_obj.get("login") if isinstance(user_obj, dict) and isinstance(user_obj.get("login"), str) else None
    labels = [
        lbl["name"]
        for lbl in (issue_data.get("labels") or [])
        if isinstance(lbl, dict) and isinstance(lbl.get("name"), str)
    ]

    metadata: dict[str, Any] = {
        "owner": owner,
        "repo": repo,
        "issue_number": number,
        "state": issue_data.get("state") if isinstance(issue_data.get("state"), str) else None,
        "labels": labels,
        "comments_fetched": fetched_count,
        "author_association": issue_assoc,
        "comment_author_associations": sorted(set(comment_assocs)),
        "maintainer_endorsed": maintainer_endorsed,
        "sanitization_notes": all_notes,
    }
    if repo_root is not None:
        metadata["repo_contracts"] = read_repo_contracts(repo_root)

    return TaskBrief(
        source="github_issue",
        trust="untrusted",
        title=clean_title or f"Issue #{number}",
        body=full_body,
        issue_url=canonical_url,
        issue_author=issue_author,
        raw_metadata=metadata,
    )
