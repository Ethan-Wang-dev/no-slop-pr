"""Unit tests for scripts/update_stats.py (badge stats + opt-in list); no network."""

from __future__ import annotations

import contextlib
import email.message
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from typing import Any
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SCRIPT_PATH = os.path.join(REPO_ROOT, "scripts", "update_stats.py")
REPO_STATS_DIR = os.path.join(REPO_ROOT, "stats")


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location("update_stats", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["update_stats"] = module
    spec.loader.exec_module(module)
    return module


update_stats = _load_script()

HEADER = "# opt-in list header\n# second comment line\n"
FIXED_NOW = "2026-12-30T00:00:00Z"


class FakeSearch:
    """Records search URLs and serves canned pages keyed by query string.

    Repository API URLs are recorded in `repo_calls` and answered from `stars`
    (keyed by lowercased owner/name, default 0).
    """

    def __init__(self, responses: dict[str, list[dict[str, Any]]], stars: dict[str, int] | None = None) -> None:
        self.responses = responses
        self.stars = stars or {}
        self.calls: list[tuple[str, int, int, str]] = []
        self.repo_calls: list[tuple[str, str]] = []

    def __call__(self, url: str, token: str) -> dict[str, Any]:
        if url.startswith(update_stats.REPO_API_PREFIX):
            self.repo_calls.append((url, token))
            return {"stargazers_count": self.stars.get(url[len(update_stats.REPO_API_PREFIX) :].lower(), 0)}
        params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        query, page, per_page = params["q"][0], int(params["page"][0]), int(params["per_page"][0])
        self.calls.append((query, page, per_page, token))
        pages = self.responses[query]
        return pages[page - 1]

    @property
    def queries(self) -> list[str]:
        return [q for q, _, _, _ in self.calls]


def _items(count: int, repos: list[str]) -> list[dict[str, Any]]:
    return [{"repository_url": f"https://api.github.com/repos/{repos[i % len(repos)]}"} for i in range(count)]


def _page(total: int, items: list[dict[str, Any]]) -> dict[str, Any]:
    return {"total_count": total, "incomplete_results": False, "items": items}


def _run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = update_stats.main(argv)
    return code, out.getvalue(), err.getvalue()


class StatsDirCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="no-slop-pr-stats-")
        self.addCleanup(self._tmp.cleanup)
        self.stats_dir = self._tmp.name

    def write(self, name: str, content: str) -> str:
        path = os.path.join(self.stats_dir, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        return path

    def read(self, name: str) -> str:
        with open(os.path.join(self.stats_dir, name), "r", encoding="utf-8") as fh:
            return fh.read()

    def listing(self) -> dict[str, str]:
        return {name: self.read(name) for name in sorted(os.listdir(self.stats_dir))}


class TestSearchQueries(unittest.TestCase):
    def test_maintainer_query_exact_pagination_and_distinct_repos(self) -> None:
        q = update_stats.MAINTAINER_QUERY
        self.assertEqual(q, "is:pr is:merged author:Ethan-Wang-dev -user:Ethan-Wang-dev -repo:legeling/awesome-codex-pet")
        fake = FakeSearch({q: [_page(130, _items(100, ["a/one", "b/two"])), _page(130, _items(30, ["c/three", "a/one"]))]})
        counts = update_stats.compute_counts(update_stats.OptIn(), "", fake)
        self.assertEqual(fake.calls, [(q, 1, 100, ""), (q, 2, 100, "")])
        self.assertEqual(counts["maintainer_merged_prs"], 130)
        self.assertEqual(counts["maintainer_repos"], 3)
        self.assertEqual(counts["maintainer_repo_stars"], 0)
        self.assertEqual(counts["community_opt_in_merged_prs"], 0)
        self.assertEqual(counts["community_opt_in_contributors"], 0)

    def test_pagination_stops_at_search_result_cap(self) -> None:
        q = "is:pr cap"
        pages = [_page(5000, _items(100, [f"o/r{n}"])) for n in range(12)]
        fake = FakeSearch({q: pages})
        total, items = update_stats.search_prs(q, "", fake)
        self.assertEqual(total, 5000)
        self.assertEqual(len(items), 1000)
        self.assertEqual([p for _, p, _, _ in fake.calls], list(range(1, 11)))

    def test_community_queries_only_listed_handles_with_repo_qualifiers(self) -> None:
        opt_in = update_stats.OptIn(contributors=["alice-dev", "Bob2"], repos=["octo/one", "octo/two"])
        q_alice = "is:pr is:merged author:alice-dev -user:alice-dev repo:octo/one repo:octo/two"
        q_bob = "is:pr is:merged author:Bob2 -user:Bob2 repo:octo/one repo:octo/two"
        fake = FakeSearch(
            {
                update_stats.MAINTAINER_QUERY: [_page(2, _items(2, ["x/y"]))],
                q_alice: [_page(7, _items(7, ["octo/one"]))],
                q_bob: [_page(250, _items(100, ["octo/two"]))],
            }
        )
        counts = update_stats.compute_counts(opt_in, "tok", fake)
        self.assertEqual(fake.queries, [update_stats.MAINTAINER_QUERY, q_alice, q_bob])
        self.assertEqual(counts["community_opt_in_merged_prs"], 257)
        self.assertEqual(counts["community_opt_in_contributors"], 2)

    def test_community_queries_request_one_item_per_page(self) -> None:
        opt_in = update_stats.OptIn(contributors=["alice-dev"])
        q_alice = update_stats.community_query("alice-dev", [])
        fake = FakeSearch({update_stats.MAINTAINER_QUERY: [_page(0, [])], q_alice: [_page(42, _items(1, ["o/r"]))]})
        counts = update_stats.compute_counts(opt_in, "", fake)
        self.assertEqual(fake.calls, [(update_stats.MAINTAINER_QUERY, 1, 100, ""), (q_alice, 1, 1, "")])
        self.assertEqual(counts["community_opt_in_merged_prs"], 42)

    def test_community_query_without_repo_allowlist(self) -> None:
        self.assertEqual(update_stats.community_query("carol", []), "is:pr is:merged author:carol -user:carol")

    def test_repo_stars_fetched_once_per_unique_repo_case_insensitive(self) -> None:
        q = update_stats.MAINTAINER_QUERY
        page1 = _items(100, ["Octo/One", "b/two", "octo/one"])
        page2 = _items(30, ["OCTO/ONE", "c/three", "B/Two"])
        fake = FakeSearch({q: [_page(130, page1), _page(130, page2)]}, stars={"octo/one": 600000, "b/two": 57000, "c/three": 226})
        counts = update_stats.compute_counts(update_stats.OptIn(), "tok", fake)
        prefix = update_stats.REPO_API_PREFIX
        self.assertEqual(fake.repo_calls, [(prefix + "Octo/One", "tok"), (prefix + "b/two", "tok"), (prefix + "c/three", "tok")])
        self.assertEqual(counts["maintainer_repos"], 3)
        self.assertEqual(counts["maintainer_repo_stars"], 657226)
        self.assertEqual(list(counts), list(update_stats.COUNT_KEYS))

    def test_no_merged_prs_means_no_repo_fetches(self) -> None:
        fake = FakeSearch({update_stats.MAINTAINER_QUERY: [_page(0, [])]})
        counts = update_stats.compute_counts(update_stats.OptIn(), "", fake)
        self.assertEqual(fake.repo_calls, [])
        self.assertEqual((counts["maintainer_repos"], counts["maintainer_repo_stars"]), (0, 0))

    def test_bad_repo_response_or_foreign_url_is_a_fetch_error(self) -> None:
        for payload in ({}, {"stargazers_count": "12"}, {"stargazers_count": True}, {"stargazers_count": -1}):
            with self.assertRaises(update_stats.FetchError, msg=repr(payload)):
                update_stats.repo_stars(update_stats.REPO_API_PREFIX + "o/r", "", lambda url, token, p=payload: p)

        def forbidden(url: str, token: str) -> dict[str, Any]:
            raise AssertionError("fetched a non-GitHub repository URL")

        with self.assertRaises(update_stats.FetchError):
            update_stats.repo_stars("https://example.com/repos/o/r", "tok", forbidden)

    def test_incomplete_results_is_a_fetch_error(self) -> None:
        fake = FakeSearch({"q": [{"total_count": 3, "incomplete_results": True, "items": []}]})
        with self.assertRaises(update_stats.FetchError):
            update_stats.search_prs("q", "", fake)


class _FakeResponse(io.BytesIO):
    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class TestHttp(unittest.TestCase):
    def _fetch_capturing(self, env: dict[str, str]) -> Any:
        captured: list[Any] = []

        def fake_urlopen(req: Any, timeout: float) -> _FakeResponse:
            captured.append(req)
            return _FakeResponse(json.dumps(_page(0, [])).encode("utf-8"))

        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(update_stats.urllib.request, "urlopen", fake_urlopen):
            token = os.environ.get("GITHUB_TOKEN", "").strip()
            data = update_stats.fetch_json(update_stats.search_url("is:pr", 1), token)
        self.assertEqual(data["total_count"], 0)
        self.assertEqual(len(captured), 1)
        return captured[0]

    def test_token_header_only_when_env_present(self) -> None:
        with_token = self._fetch_capturing({"GITHUB_TOKEN": "test-token-value"})
        self.assertEqual(with_token.get_header("Authorization"), "Bearer test-token-value")
        self.assertEqual(with_token.get_header("Accept"), "application/vnd.github+json")
        self.assertIn("no-slop-pr", with_token.get_header("User-agent"))

        without_token = self._fetch_capturing({})
        self.assertNotIn("Authorization", without_token.headers)
        self.assertEqual(without_token.get_header("Accept"), "application/vnd.github+json")

    def test_main_passes_env_token_to_fetch(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="no-slop-pr-stats-")
        self.addCleanup(tmp.cleanup)
        with open(os.path.join(tmp.name, "opt-in.yml"), "w", encoding="utf-8") as fh:
            fh.write("contributors: []\nrepos: []\n")
        fake = FakeSearch({update_stats.MAINTAINER_QUERY: [_page(0, [])]})
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "env-token"}, clear=True), mock.patch.object(update_stats, "fetch_json", fake):
            code, _, err = _run(["--dry-run", "--stats-dir", tmp.name])
        self.assertEqual(code, 0, err)
        self.assertEqual([t for _, _, _, t in fake.calls], ["env-token"])

    def test_network_error_exits_1(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="no-slop-pr-stats-")
        self.addCleanup(tmp.cleanup)
        with open(os.path.join(tmp.name, "opt-in.yml"), "w", encoding="utf-8") as fh:
            fh.write("contributors: []\nrepos: []\n")

        def offline(req: Any, timeout: float) -> Any:
            raise urllib.error.URLError("offline")

        with mock.patch.object(update_stats.urllib.request, "urlopen", offline):
            code, out, err = _run(["--stats-dir", tmp.name])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("network error", err)
        self.assertEqual(sorted(os.listdir(tmp.name)), ["opt-in.yml"])


def _http_error(code: int, headers: dict[str, str], message: str = "API rate limit exceeded") -> urllib.error.HTTPError:
    hdrs = email.message.Message()
    for name, value in headers.items():
        hdrs[name] = value
    body = io.BytesIO(json.dumps({"message": message}).encode("utf-8"))
    return urllib.error.HTTPError(update_stats.SEARCH_URL, code, "error", hdrs, body)


class TestRateLimit(unittest.TestCase):
    """Rate-limit retries; sleep and clock are patched so nothing waits."""

    def _fetch(self, errors: list[urllib.error.HTTPError], now: float = 1_000_000.0) -> tuple[Any, list[float], int]:
        sleeps: list[float] = []
        calls = [0]

        def fake_urlopen(req: Any, timeout: float) -> _FakeResponse:
            calls[0] += 1
            if errors:
                raise errors.pop(0)
            return _FakeResponse(json.dumps(_page(3, [])).encode("utf-8"))

        result: Any = None
        with mock.patch.object(update_stats.urllib.request, "urlopen", fake_urlopen), mock.patch.object(
            update_stats, "_sleep", sleeps.append
        ), mock.patch.object(update_stats, "_now", lambda: now), contextlib.redirect_stderr(io.StringIO()):
            try:
                result = update_stats.fetch_json(update_stats.search_url("is:pr", 1), "")
            except update_stats.FetchError as exc:
                result = exc
        return result, sleeps, calls[0]

    def test_429_retry_after_retries_then_succeeds_with_capped_wait(self) -> None:
        errors = [_http_error(429, {"Retry-After": "7"}), _http_error(429, {"Retry-After": "900"})]
        data, sleeps, calls = self._fetch(errors)
        self.assertEqual(data["total_count"], 3)
        self.assertEqual(sleeps, [7.0, float(update_stats.RATE_LIMIT_MAX_WAIT_SECONDS)])
        self.assertEqual(update_stats.RATE_LIMIT_MAX_WAIT_SECONDS, 120)
        self.assertEqual(calls, 3)

    def test_403_remaining_zero_waits_until_reset(self) -> None:
        errors = [_http_error(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1000030"})]
        data, sleeps, calls = self._fetch(errors, now=1_000_000.0)
        self.assertEqual(data["total_count"], 3)
        self.assertEqual(sleeps, [31.0])
        self.assertEqual(calls, 2)

    def test_429_without_hints_uses_default_wait(self) -> None:
        data, sleeps, _ = self._fetch([_http_error(429, {})])
        self.assertEqual(data["total_count"], 3)
        self.assertEqual(sleeps, [float(update_stats.RATE_LIMIT_DEFAULT_WAIT_SECONDS)])

    def test_plain_403_fails_without_sleeping(self) -> None:
        errors = [_http_error(403, {"X-RateLimit-Remaining": "12"}, message="Resource not accessible")]
        exc, sleeps, calls = self._fetch(errors)
        self.assertIsInstance(exc, update_stats.FetchError)
        self.assertIn("HTTP 403: Resource not accessible", str(exc))
        self.assertNotIn("rate limited", str(exc))
        self.assertEqual((sleeps, calls), ([], 1))

    def test_repo_fetch_retries_rate_limit_through_fetch_json(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="no-slop-pr-stats-")
        self.addCleanup(tmp.cleanup)
        with open(os.path.join(tmp.name, "opt-in.yml"), "w", encoding="utf-8") as fh:
            fh.write("contributors: []\nrepos: []\n")
        repo_url = update_stats.REPO_API_PREFIX + "octo/one"
        errors = [_http_error(429, {"Retry-After": "4"})]
        seen: list[tuple[str, str | None]] = []
        sleeps: list[float] = []

        def fake_urlopen(req: Any, timeout: float) -> _FakeResponse:
            seen.append((req.full_url, req.get_header("Authorization")))
            if req.full_url == repo_url:
                if errors:
                    raise errors.pop(0)
                return _FakeResponse(json.dumps({"stargazers_count": 1234}).encode("utf-8"))
            self.assertTrue(req.full_url.startswith(update_stats.SEARCH_URL), req.full_url)
            items = [{"repository_url": repo_url}, {"repository_url": update_stats.REPO_API_PREFIX + "Octo/One"}]
            return _FakeResponse(json.dumps(_page(2, items)).encode("utf-8"))

        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok"}, clear=True), mock.patch.object(
            update_stats.urllib.request, "urlopen", fake_urlopen
        ), mock.patch.object(update_stats, "_sleep", sleeps.append):
            code, out, err = _run(["--dry-run", "--stats-dir", tmp.name])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["maintainer_repo_stars"], 1234)
        self.assertEqual(sleeps, [4.0])
        self.assertEqual([u for u, _ in seen][1:], [repo_url, repo_url])
        self.assertEqual({auth for _, auth in seen}, {"Bearer tok"})

    def test_retries_exhausted_exits_1_and_leaves_stats_untouched(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="no-slop-pr-stats-")
        self.addCleanup(tmp.cleanup)
        files = {"opt-in.yml": "contributors: []\nrepos: []\n", "merged-prs.json": '{"old": true}\n', "badge-community.json": "{}\n"}
        for name, content in files.items():
            with open(os.path.join(tmp.name, name), "w", encoding="utf-8") as fh:
                fh.write(content)
        sleeps: list[float] = []

        def always_limited(req: Any, timeout: float) -> Any:
            raise _http_error(429, {"Retry-After": "5"})

        with mock.patch.object(update_stats.urllib.request, "urlopen", always_limited), mock.patch.object(update_stats, "_sleep", sleeps.append):
            code, out, err = _run(["--stats-dir", tmp.name])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("HTTP 429", err)
        self.assertIn("gave up after 3 retries", err)
        self.assertEqual(sleeps, [5.0] * update_stats.RATE_LIMIT_RETRIES)
        for name, content in files.items():
            with open(os.path.join(tmp.name, name), "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), content, name)
        self.assertEqual(sorted(os.listdir(tmp.name)), sorted(files))


class TestUpdateCommand(StatsDirCase):
    COUNTS = {
        "maintainer_merged_prs": 4,
        "maintainer_repos": 2,
        "maintainer_repo_stars": 1500,
        "community_opt_in_merged_prs": 0,
        "community_opt_in_contributors": 0,
    }

    def _fake(self) -> FakeSearch:
        return FakeSearch({update_stats.MAINTAINER_QUERY: [_page(4, _items(4, ["a/one", "b/two"]))]}, stars={"a/one": 1000, "b/two": 500})

    def _main(self, argv: list[str], now: str = FIXED_NOW) -> tuple[int, str, str]:
        with mock.patch.object(update_stats, "fetch_json", self._fake()), mock.patch.object(update_stats, "utc_now", lambda: now):
            return _run(argv + ["--stats-dir", self.stats_dir])

    def test_writes_four_files_then_keeps_updated_at_when_counts_unchanged(self) -> None:
        self.write("opt-in.yml", "contributors: []\nrepos: []\n")
        code, _, err = self._main([])
        self.assertEqual(code, 0, err)
        first = self.listing()
        self.assertEqual(
            sorted(first), ["badge-community.json", "badge-maintainer.json", "badge-stars.json", "merged-prs.json", "opt-in.yml"]
        )
        self.assertEqual(json.loads(first["merged-prs.json"]), {**self.COUNTS, "updated_at": FIXED_NOW})
        self.assertEqual(json.loads(first["badge-stars.json"])["message"], "1.5k\u2605")

        code, _, err = self._main([], now="2027-01-05T00:00:00Z")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.listing(), first)
        self.assertIn("stats unchanged", err)

    def test_changed_counts_refresh_updated_at(self) -> None:
        self.write("opt-in.yml", "contributors: []\nrepos: []\n")
        old = {**self.COUNTS, "maintainer_merged_prs": 3, "updated_at": "2026-01-01T00:00:00Z"}
        self.write("merged-prs.json", json.dumps(old, indent=2) + "\n")
        code, _, err = self._main([])
        self.assertEqual(code, 0, err)
        data = json.loads(self.read("merged-prs.json"))
        self.assertEqual(list(data), [*update_stats.COUNT_KEYS, "updated_at"])
        self.assertEqual(data["updated_at"], FIXED_NOW)
        self.assertEqual(data["maintainer_merged_prs"], 4)

    def test_stars_change_alone_refreshes_updated_at(self) -> None:
        self.write("opt-in.yml", "contributors: []\nrepos: []\n")
        for previous in ({**self.COUNTS, "maintainer_repo_stars": 1499}, {k: v for k, v in self.COUNTS.items() if k != "maintainer_repo_stars"}):
            self.write("merged-prs.json", json.dumps({**previous, "updated_at": "2026-01-01T00:00:00Z"}, indent=2) + "\n")
            code, _, err = self._main([])
            self.assertEqual(code, 0, err)
            data = json.loads(self.read("merged-prs.json"))
            self.assertEqual(data, {**self.COUNTS, "updated_at": FIXED_NOW})

    def test_build_stats_keeps_updated_at_only_when_stars_also_match(self) -> None:
        previous = {**self.COUNTS, "updated_at": "2026-01-01T00:00:00Z"}
        self.assertEqual(update_stats.build_stats(dict(self.COUNTS), previous, FIXED_NOW)["updated_at"], "2026-01-01T00:00:00Z")
        bumped = {**self.COUNTS, "maintainer_repo_stars": 1501}
        self.assertEqual(update_stats.build_stats(bumped, previous, FIXED_NOW)["updated_at"], FIXED_NOW)

    def test_dry_run_writes_nothing(self) -> None:
        self.write("opt-in.yml", "contributors: []\nrepos: []\n")
        before = self.listing()
        code, out, err = self._main(["--dry-run"])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.listing(), before)
        self.assertEqual(json.loads(out)["maintainer_merged_prs"], 4)
        self.assertEqual(json.loads(out)["maintainer_repo_stars"], 1500)
        self.assertIn("dry-run", err)

    def test_malformed_opt_in_exits_2(self) -> None:
        self.write("opt-in.yml", "contributors: not-a-list\n")
        code, _, err = self._main([])
        self.assertEqual(code, 2)
        self.assertIn("must be a list", err)


class TestBadges(unittest.TestCase):
    def test_badge_schema_and_messages(self) -> None:
        stats = {
            "maintainer_merged_prs": 80,
            "maintainer_repos": 9,
            "maintainer_repo_stars": 657226,
            "community_opt_in_merged_prs": 1,
            "community_opt_in_contributors": 1,
        }
        maintainer, community, stars = update_stats.render_badges(stats)
        for badge in (maintainer, community, stars):
            self.assertEqual(list(badge), ["schemaVersion", "label", "message", "color"])
            self.assertEqual(badge["schemaVersion"], 1)
            self.assertEqual({type(badge[k]) for k in ("label", "message", "color")}, {str})
        self.assertEqual(maintainer["message"], "80 in 9 repos")
        self.assertEqual(community["message"], "1 from 1 contributor")
        self.assertEqual(stars, {"schemaVersion": 1, "label": "merged into repos with", "message": "657k\u2605", "color": "yellow"})

    def test_compact_count_rounds_down(self) -> None:
        cases = {
            0: "0",
            999: "999",
            1000: "1k",
            1049: "1k",
            1099: "1k",
            1100: "1.1k",
            1250: "1.2k",
            99999: "99.9k",
            100000: "100k",
            657226: "657k",
            999999: "999k",
            1000000: "1M",
            1250000: "1.2M",
            99999999: "99.9M",
            657226000: "657M",
            1500000000: "1500M",
        }
        self.assertEqual({n: update_stats.compact_count(n) for n in cases}, cases)

    def test_committed_snapshots_match_renderer(self) -> None:
        with open(os.path.join(REPO_STATS_DIR, "merged-prs.json"), "r", encoding="utf-8") as fh:
            raw = fh.read()
        stats = json.loads(raw)
        rendered = update_stats.render_outputs(stats)
        self.assertEqual(rendered["merged-prs.json"], raw)
        self.assertEqual(list(stats), [*update_stats.COUNT_KEYS, "updated_at"])
        for name in ("badge-maintainer.json", "badge-community.json", "badge-stars.json"):
            with open(os.path.join(REPO_STATS_DIR, name), "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), rendered[name], name)
        self.assertRegex(stats["updated_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

    def test_committed_opt_in_list_round_trips(self) -> None:
        with open(os.path.join(REPO_STATS_DIR, "opt-in.yml"), "r", encoding="utf-8") as fh:
            raw = fh.read()
        parsed = update_stats.parse_opt_in(raw)
        self.assertEqual(update_stats.render_opt_in(parsed), raw)
        self.assertEqual((parsed.contributors, parsed.repos), ([], []))


class TestOptInList(StatsDirCase):
    def test_parser_accepts_inline_and_block_lists(self) -> None:
        text = HEADER + "\ncontributors:\n  - zed\n  - 'amy'  # trailing comment\nrepos: [octo/one, \"octo/two\"]\n"
        parsed = update_stats.parse_opt_in(text)
        self.assertEqual(parsed.header, ["# opt-in list header", "# second comment line"])
        self.assertEqual(parsed.contributors, ["zed", "amy"])
        self.assertEqual(parsed.repos, ["octo/one", "octo/two"])

    def test_parser_strips_comments_after_keys_and_keeps_hash_inside_values(self) -> None:
        self.assertEqual(update_stats._strip_comment("# whole value"), "")
        self.assertEqual(update_stats._strip_comment("[]  # c"), "[]")
        self.assertEqual(update_stats._strip_comment("a#b"), "a#b")
        parsed = update_stats.parse_opt_in("contributors: # block list follows\n  - amy # note\n  -   # empty item\nrepos: []  # c\n")
        self.assertEqual((parsed.contributors, parsed.repos), (["amy"], []))
        parsed = update_stats.parse_opt_in("contributors:\t# tab comment\n- zed\nrepos: [octo/one] # c\n")
        self.assertEqual((parsed.contributors, parsed.repos), (["zed"], ["octo/one"]))
        with self.assertRaises(update_stats.StatsError) as ctx:
            update_stats.parse_opt_in("contributors: [a#b]\n")
        self.assertIn("a#b", str(ctx.exception))

    def test_parser_strips_utf8_bom(self) -> None:
        parsed = update_stats.parse_opt_in("\ufeff" + HEADER + "contributors: [amy]\nrepos: []\n")
        self.assertEqual(parsed.header, ["# opt-in list header", "# second comment line"])
        self.assertEqual(parsed.contributors, ["amy"])

    def test_parser_accepts_zero_indented_block_lists(self) -> None:
        parsed = update_stats.parse_opt_in("contributors:\n- alice\n- bob\nrepos:\n- octo/one\n")
        self.assertEqual(parsed.contributors, ["alice", "bob"])
        self.assertEqual(parsed.repos, ["octo/one"])

    def test_parser_dedupes_mixed_case_and_counts_once(self) -> None:
        parsed = update_stats.parse_opt_in("contributors:\n  - Alice\n  - bob\n  - alice\nrepos: [Octo/One, octo/one]\n")
        self.assertEqual(parsed.contributors, ["Alice", "bob"])
        self.assertEqual(parsed.repos, ["Octo/One"])
        q_alice, q_bob = (update_stats.community_query(login, ["Octo/One"]) for login in ("Alice", "bob"))
        fake = FakeSearch({update_stats.MAINTAINER_QUERY: [_page(0, [])], q_alice: [_page(10, [])], q_bob: [_page(1, [])]})
        counts = update_stats.compute_counts(parsed, "", fake)
        self.assertEqual(fake.queries, [update_stats.MAINTAINER_QUERY, q_alice, q_bob])
        self.assertEqual(counts["community_opt_in_merged_prs"], 11)
        self.assertEqual(counts["community_opt_in_contributors"], 2)

    def test_parser_rejects_unknown_key_and_bad_repo(self) -> None:
        with self.assertRaises(update_stats.StatsError):
            update_stats.parse_opt_in("contributors: []\nextra: []\n")
        with self.assertRaises(update_stats.StatsError):
            update_stats.parse_opt_in("contributors: []\nrepos: [not a repo]\n")
        with self.assertRaises(update_stats.StatsError):
            update_stats.parse_opt_in("contributors: [bad login]\n")

    def test_opt_in_then_dedupe_then_opt_out(self) -> None:
        self.write("opt-in.yml", HEADER + "\ncontributors: []\nrepos: [octo/one]\n")

        self.assertEqual(_run(["--opt-in", "zed", "--stats-dir", self.stats_dir])[:2], (0, "changed\n"))
        self.assertEqual(_run(["--opt-in", "Amy-1", "--stats-dir", self.stats_dir])[:2], (0, "changed\n"))
        self.assertEqual(
            self.read("opt-in.yml"),
            HEADER + "\ncontributors:\n  - Amy-1\n  - zed\nrepos:\n  - octo/one\n",
        )

        self.assertEqual(_run(["--opt-in", "ZED", "--stats-dir", self.stats_dir])[:2], (0, "unchanged\n"))
        self.assertEqual(update_stats.parse_opt_in(self.read("opt-in.yml")).contributors, ["Amy-1", "zed"])

        self.assertEqual(_run(["--opt-out", "amy-1", "--stats-dir", self.stats_dir])[:2], (0, "changed\n"))
        self.assertEqual(_run(["--opt-out", "amy-1", "--stats-dir", self.stats_dir])[:2], (0, "unchanged\n"))
        self.assertEqual(_run(["--opt-out", "zed", "--stats-dir", self.stats_dir])[:2], (0, "changed\n"))
        self.assertEqual(self.read("opt-in.yml"), HEADER + "\ncontributors: []\nrepos:\n  - octo/one\n")

    def test_opt_in_collapses_existing_case_duplicates(self) -> None:
        self.write("opt-in.yml", "contributors: [Zed, zed, amy]\nrepos: []\n")
        self.assertEqual(_run(["--opt-in", "amy", "--stats-dir", self.stats_dir])[:2], (0, "changed\n"))
        self.assertEqual(update_stats.parse_opt_in(self.read("opt-in.yml")).contributors, ["amy", "Zed"])

    def test_invalid_login_exits_2_without_writing(self) -> None:
        original = "contributors: []\nrepos: []\n"
        self.write("opt-in.yml", original)
        for login in ("-lead", "trail-", "dou--ble", "has space", "a" * 40, "bot[bot]", ""):
            code, out, err = _run([f"--opt-in={login}", "--stats-dir", self.stats_dir])
            self.assertEqual((code, out), (2, ""), login)
            self.assertIn("invalid GitHub login", err)
        self.assertEqual(self.read("opt-in.yml"), original)

    def test_opt_in_edit_never_touches_network(self) -> None:
        self.write("opt-in.yml", "contributors: []\nrepos: []\n")

        def forbidden(*_: object, **__: object) -> Any:
            raise AssertionError("network used during opt-in edit")

        with mock.patch.object(update_stats.urllib.request, "urlopen", forbidden):
            self.assertEqual(_run(["--opt-in", "zed", "--stats-dir", self.stats_dir])[:2], (0, "changed\n"))

    def test_dry_run_opt_in_reports_without_writing(self) -> None:
        original = "contributors: []\nrepos: []\n"
        self.write("opt-in.yml", original)
        self.assertEqual(_run(["--opt-in", "zed", "--dry-run", "--stats-dir", self.stats_dir])[:2], (0, "changed\n"))
        self.assertEqual(self.read("opt-in.yml"), original)

    def test_opt_in_and_opt_out_are_mutually_exclusive(self) -> None:
        self.write("opt-in.yml", "contributors: []\nrepos: []\n")
        code, _, _ = _run(["--opt-in", "a", "--opt-out", "b", "--stats-dir", self.stats_dir])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
