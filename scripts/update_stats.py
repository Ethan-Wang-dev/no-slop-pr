#!/usr/bin/env python3
"""Refresh merged-PR badge stats and edit the community opt-in list.

Stats come only from public GitHub search results for the maintainer and for
handles listed in stats/opt-in.yml, plus the public star counts of the repos
the maintainer's merged PRs landed in. Nothing is ever added to PR bodies.

Usage:
  python3 scripts/update_stats.py [--dry-run] [--stats-dir DIR]
  python3 scripts/update_stats.py --opt-in LOGIN  [--stats-dir DIR]
  python3 scripts/update_stats.py --opt-out LOGIN [--stats-dir DIR]

Exit codes: 0 ok, 1 HTTP/network error, 2 usage or parse error.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Sequence

SEARCH_URL = "https://api.github.com/search/issues"
REPO_API_PREFIX = "https://api.github.com/repos/"
USER_AGENT = "no-slop-pr-stats"
PER_PAGE = 100
SEARCH_RESULT_CAP = 1000
HTTP_TIMEOUT_SECONDS = 30
RATE_LIMIT_RETRIES = 3
RATE_LIMIT_DEFAULT_WAIT_SECONDS = 60
RATE_LIMIT_MAX_WAIT_SECONDS = 120

MAINTAINER = "Ethan-Wang-dev"
MAINTAINER_QUERY = f"is:pr is:merged author:{MAINTAINER} -user:{MAINTAINER} -repo:legeling/awesome-codex-pet"

DEFAULT_STATS_DIR = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "stats"))
OPT_IN_FILE = "opt-in.yml"
STATS_FILE = "merged-prs.json"
MAINTAINER_BADGE_FILE = "badge-maintainer.json"
COMMUNITY_BADGE_FILE = "badge-community.json"
STARS_BADGE_FILE = "badge-stars.json"

COUNT_KEYS = (
    "maintainer_merged_prs",
    "maintainer_repos",
    "maintainer_repo_stars",
    "community_opt_in_merged_prs",
    "community_opt_in_contributors",
)
OPT_IN_KEYS = ("contributors", "repos")

LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")
REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}/[A-Za-z0-9._-]{1,100}$")
_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*)$")
_ITEM_RE = re.compile(r"^\s*-\s*(.*)$")

FetchFn = Callable[[str, str], dict[str, Any]]

# Injectable so tests never sleep or read the real clock.
_sleep: Callable[[float], None] = time.sleep
_now: Callable[[], float] = time.time


class StatsError(Exception):
    """Usage, parse, or validation problem (exit code 2)."""


class FetchError(Exception):
    """HTTP, network, or unexpected API response problem (exit code 1)."""


# ---------------------------------------------------------------------------
# opt-in.yml: minimal tolerant parser + renderer
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class OptIn:
    header: list[str] = dataclasses.field(default_factory=list)
    contributors: list[str] = dataclasses.field(default_factory=list)
    repos: list[str] = dataclasses.field(default_factory=list)


def _strip_comment(value: str) -> str:
    return re.split(r"(?:^|\s+)#", value, maxsplit=1)[0].strip()


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1].strip()
    return value


def _dedupe_casefold(values: list[str]) -> list[str]:
    """Drop case-insensitive duplicates, keeping the first spelling and order."""
    seen: dict[str, str] = {}
    for value in values:
        seen.setdefault(value.lower(), value)
    return list(seen.values())


def parse_opt_in(text: str) -> OptIn:
    """Parse comments, `key: []`, inline `[a, b]`, and block `- item` lists."""
    if text.startswith("\ufeff"):
        text = text[1:]
    result = OptIn()
    lists: dict[str, list[str]] = {}
    current: str | None = None
    seen_key = False
    for lineno, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            if not seen_key:
                result.header.append(raw.rstrip())
            continue
        item = _ITEM_RE.match(raw)
        if item:
            if current is None:
                raise StatsError(f"{OPT_IN_FILE}:{lineno}: list item without a key")
            value = _unquote(_strip_comment(item.group(1)))
            if value:
                lists[current].append(value)
            continue
        key_match = _KEY_RE.match(raw)
        if not key_match:
            raise StatsError(f"{OPT_IN_FILE}:{lineno}: cannot parse line: {stripped!r}")
        key, value = key_match.group(1), _strip_comment(key_match.group(2))
        if key not in OPT_IN_KEYS:
            raise StatsError(f"{OPT_IN_FILE}:{lineno}: unknown key {key!r} (expected one of {', '.join(OPT_IN_KEYS)})")
        if key in lists:
            raise StatsError(f"{OPT_IN_FILE}:{lineno}: duplicate key {key!r}")
        seen_key = True
        lists[key] = []
        current = None
        if not value:
            current = key
        elif value.startswith("[") and value.endswith("]"):
            lists[key] = [_unquote(v) for v in value[1:-1].split(",") if _unquote(v)]
        else:
            raise StatsError(f"{OPT_IN_FILE}:{lineno}: {key!r} must be a list")

    while result.header and not result.header[-1].strip():
        result.header.pop()
    result.contributors = _dedupe_casefold(lists.get("contributors", []))
    result.repos = _dedupe_casefold(lists.get("repos", []))
    for login in result.contributors:
        if not LOGIN_RE.match(login):
            raise StatsError(f"{OPT_IN_FILE}: invalid GitHub login in contributors: {login!r}")
    for repo in result.repos:
        if not REPO_RE.match(repo):
            raise StatsError(f"{OPT_IN_FILE}: invalid repo in repos (expected owner/name): {repo!r}")
    return result


def _render_list(key: str, values: list[str]) -> list[str]:
    if not values:
        return [f"{key}: []"]
    return [f"{key}:", *(f"  - {v}" for v in values)]


def render_opt_in(opt_in: OptIn) -> str:
    lines = list(opt_in.header)
    if lines:
        lines.append("")
    lines.extend(_render_list("contributors", opt_in.contributors))
    lines.extend(_render_list("repos", opt_in.repos))
    return "\n".join(lines) + "\n"


def edit_opt_in(opt_in: OptIn, login: str, add: bool) -> bool:
    """Add or remove `login` (case-insensitive); return True when the list changed."""
    if not LOGIN_RE.match(login):
        raise StatsError(f"invalid GitHub login: {login!r}")
    lowered = login.lower()
    present = [c for c in opt_in.contributors if c.lower() == lowered]
    others = [c for c in opt_in.contributors if c.lower() != lowered]
    deduped: dict[str, str] = {}
    for c in others:
        deduped.setdefault(c.lower(), c)
    if add:
        deduped[lowered] = present[0] if present else login
    new_list = sorted(deduped.values(), key=str.lower)
    changed = new_list != opt_in.contributors
    opt_in.contributors = new_list
    return changed


# ---------------------------------------------------------------------------
# GitHub search
# ---------------------------------------------------------------------------


def build_request(url: str, token: str) -> urllib.request.Request:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return urllib.request.Request(url, headers=headers, method="GET")


def _header_int(headers: Any, name: str) -> int | None:
    value = headers.get(name) if headers is not None else None
    try:
        return int(str(value).strip()) if value is not None else None
    except ValueError:
        return None


def rate_limit_wait(exc: urllib.error.HTTPError) -> float | None:
    """Seconds to wait before retrying a rate-limited response, or None if it is not one.

    429 is always a rate limit; 403 only with Retry-After or X-RateLimit-Remaining: 0.
    """
    headers = exc.headers
    has_retry_after = headers is not None and headers.get("Retry-After") is not None
    if exc.code != 429 and not (exc.code == 403 and (has_retry_after or _header_int(headers, "X-RateLimit-Remaining") == 0)):
        return None
    retry_after = _header_int(headers, "Retry-After")
    reset = _header_int(headers, "X-RateLimit-Reset")
    if retry_after is not None:
        wait = retry_after
    elif reset is not None:
        wait = reset - _now() + 1
    else:
        wait = RATE_LIMIT_DEFAULT_WAIT_SECONDS
    return float(min(max(wait, 1), RATE_LIMIT_MAX_WAIT_SECONDS))


def fetch_json(url: str, token: str) -> dict[str, Any]:
    req = build_request(url, token)
    attempt = 0
    while True:
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
                body = resp.read()
            break
        except urllib.error.HTTPError as exc:
            wait = rate_limit_wait(exc)
            if wait is not None and attempt < RATE_LIMIT_RETRIES:
                attempt += 1
                print(f"GitHub rate limit (HTTP {exc.code}); retry {attempt}/{RATE_LIMIT_RETRIES} in {wait:.0f}s", file=sys.stderr)
                _sleep(wait)
                continue
            detail = ""
            try:
                detail = json.loads(exc.read().decode("utf-8", "replace")).get("message", "")
            except (ValueError, AttributeError, OSError):
                detail = ""
            suffix = f" (rate limited; gave up after {attempt} retries)" if wait is not None else ""
            raise FetchError(f"GitHub API returned HTTP {exc.code}{': ' + detail if detail else ''} for {url}{suffix}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise FetchError(f"network error contacting GitHub: {reason}") from exc
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FetchError(f"GitHub API returned invalid JSON for {url}") from exc
    if not isinstance(data, dict):
        raise FetchError(f"GitHub API returned unexpected payload for {url}")
    return data


def search_url(query: str, page: int, per_page: int = PER_PAGE) -> str:
    return SEARCH_URL + "?" + urllib.parse.urlencode({"q": query, "per_page": per_page, "page": page})


def _validated_page(data: dict[str, Any], query: str) -> tuple[int, list[dict[str, Any]]]:
    total, items = data.get("total_count"), data.get("items")
    if not isinstance(total, int) or isinstance(total, bool) or not isinstance(items, list):
        raise FetchError(f"unexpected search response for query {query!r}")
    if data.get("incomplete_results") is True:
        raise FetchError(f"GitHub search returned incomplete results for query {query!r}; retry later")
    return total, items


def search_prs(query: str, token: str, fetch: FetchFn, all_pages: bool = True) -> tuple[int, list[dict[str, Any]]]:
    """Return (total_count, items); items are paginated up to the 1000-result search cap.

    With all_pages=False only total_count matters, so a single 1-item page is requested.
    """
    total, items = _validated_page(fetch(search_url(query, 1, PER_PAGE if all_pages else 1), token), query)
    collected = list(items)
    target = min(total, SEARCH_RESULT_CAP)
    page = 1
    while all_pages and items and len(collected) < target and page * PER_PAGE < SEARCH_RESULT_CAP:
        page += 1
        _, items = _validated_page(fetch(search_url(query, page), token), query)
        collected.extend(items)
    return total, collected[:SEARCH_RESULT_CAP]


def community_query(login: str, repos: Sequence[str]) -> str:
    query = f"is:pr is:merged author:{login} -user:{login}"
    return query + "".join(f" repo:{r}" for r in repos)


def repo_stars(repo_url: str, token: str, fetch: FetchFn) -> int:
    """Return `stargazers_count` for one GitHub repository API URL."""
    if not repo_url.startswith(REPO_API_PREFIX):
        raise FetchError(f"unexpected repository_url in search results: {repo_url!r}")
    stars = fetch(repo_url, token).get("stargazers_count")
    if not isinstance(stars, int) or isinstance(stars, bool) or stars < 0:
        raise FetchError(f"unexpected repository response for {repo_url}")
    return stars


def compute_counts(opt_in: OptIn, token: str, fetch: FetchFn) -> dict[str, int]:
    maint_total, maint_items = search_prs(MAINTAINER_QUERY, token, fetch)
    urls = [item.get("repository_url") for item in maint_items if isinstance(item, dict)]
    repo_urls = _dedupe_casefold([url for url in urls if isinstance(url, str) and url])
    stars_total = sum(repo_stars(url, token, fetch) for url in repo_urls)
    community_total = 0
    for login in opt_in.contributors:
        total, _ = search_prs(community_query(login, opt_in.repos), token, fetch, all_pages=False)
        community_total += total
    return {
        "maintainer_merged_prs": maint_total,
        "maintainer_repos": len(repo_urls),
        "maintainer_repo_stars": stars_total,
        "community_opt_in_merged_prs": community_total,
        "community_opt_in_contributors": len(opt_in.contributors),
    }


# ---------------------------------------------------------------------------
# Rendering + file output
# ---------------------------------------------------------------------------


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def compact_count(n: int) -> str:
    """Short count for badges, always rounded down: 999, 1.2k, 99.9k, 657k, 1M, 1.2M, 657M."""
    for size, suffix in ((1_000_000, "M"), (1_000, "k")):
        if n >= size:
            tenths = n * 10 // size
            if tenths >= 1000:
                return f"{n // size}{suffix}"
            whole, frac = divmod(tenths, 10)
            return f"{whole}.{frac}{suffix}" if frac else f"{whole}{suffix}"
    return str(n)


def render_badges(stats: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Return Shields.io endpoint payloads (maintainer, community, stars) for a stats dict."""
    maintainer = {
        "schemaVersion": 1,
        "label": "merged PRs",
        "message": f"{stats['maintainer_merged_prs']} in {_plural(stats['maintainer_repos'], 'repo')}",
        "color": "brightgreen",
    }
    community_prs = stats["community_opt_in_merged_prs"]
    community = {
        "schemaVersion": 1,
        "label": "opt-in community PRs",
        "message": f"{community_prs} from {_plural(stats['community_opt_in_contributors'], 'contributor')}",
        "color": "blue" if community_prs > 0 else "lightgrey",
    }
    stars = {
        "schemaVersion": 1,
        "label": "merged into repos with",
        "message": f"{compact_count(stats['maintainer_repo_stars'])}\u2605",
        "color": "yellow",
    }
    return maintainer, community, stars


def dump_json(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2) + "\n"


def utc_now() -> str:
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    return now.isoformat().replace("+00:00", "Z")


def build_stats(counts: dict[str, int], previous: dict[str, Any] | None, now: str) -> dict[str, Any]:
    """Keep the previous `updated_at` when every count is unchanged."""
    unchanged = previous is not None and all(previous.get(k) == counts[k] for k in COUNT_KEYS)
    updated_at = previous.get("updated_at") if unchanged and previous is not None else None
    stats: dict[str, Any] = {k: counts[k] for k in COUNT_KEYS}
    stats["updated_at"] = updated_at if isinstance(updated_at, str) and updated_at else now
    return stats


def render_outputs(stats: dict[str, Any]) -> dict[str, str]:
    maintainer, community, stars = render_badges(stats)
    return {
        STATS_FILE: dump_json(stats),
        MAINTAINER_BADGE_FILE: dump_json(maintainer),
        COMMUNITY_BADGE_FILE: dump_json(community),
        STARS_BADGE_FILE: dump_json(stars),
    }


def _read_text(path: str) -> str | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StatsError(f"cannot read {path}: {exc}") from exc


def load_previous(stats_dir: str) -> dict[str, Any] | None:
    path = os.path.join(stats_dir, STATS_FILE)
    text = _read_text(path)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise StatsError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise StatsError(f"{path} must contain a JSON object")
    return data


def load_opt_in(stats_dir: str) -> OptIn:
    path = os.path.join(stats_dir, OPT_IN_FILE)
    text = _read_text(path)
    if text is None:
        raise StatsError(f"missing opt-in list: {path}")
    return parse_opt_in(text)


def _write_if_changed(path: str, content: str) -> bool:
    if _read_text(path) == content:
        return False
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return True


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="update_stats.py", description="Refresh merged-PR badge stats or edit the opt-in list.")
    parser.add_argument("--stats-dir", default=DEFAULT_STATS_DIR, help="Directory holding opt-in.yml and stats JSON (default: repo stats/)")
    parser.add_argument("--dry-run", action="store_true", help="Compute and print results without writing files")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--opt-in", metavar="LOGIN", default=None, help="Add LOGIN to opt-in.yml (no network)")
    group.add_argument("--opt-out", metavar="LOGIN", default=None, help="Remove LOGIN from opt-in.yml (no network)")
    return parser


def _cmd_edit(stats_dir: str, login: str, add: bool, dry_run: bool) -> int:
    opt_in = load_opt_in(stats_dir)
    changed = edit_opt_in(opt_in, login, add)
    if changed and not dry_run:
        with open(os.path.join(stats_dir, OPT_IN_FILE), "w", encoding="utf-8") as fh:
            fh.write(render_opt_in(opt_in))
    print("changed" if changed else "unchanged")
    return 0


def _cmd_update(stats_dir: str, dry_run: bool) -> int:
    opt_in = load_opt_in(stats_dir)
    previous = load_previous(stats_dir)
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    counts = compute_counts(opt_in, token, fetch_json)
    stats = build_stats(counts, previous, utc_now())
    outputs = render_outputs(stats)
    print(outputs[STATS_FILE], end="")
    if dry_run:
        print("dry-run: no files written", file=sys.stderr)
        return 0
    written = [name for name, content in outputs.items() if _write_if_changed(os.path.join(stats_dir, name), content)]
    print(f"updated: {', '.join(written)}" if written else "stats unchanged", file=sys.stderr)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        if args.opt_in is not None:
            return _cmd_edit(args.stats_dir, args.opt_in, add=True, dry_run=args.dry_run)
        if args.opt_out is not None:
            return _cmd_edit(args.stats_dir, args.opt_out, add=False, dry_run=args.dry_run)
        return _cmd_update(args.stats_dir, args.dry_run)
    except StatsError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except FetchError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
