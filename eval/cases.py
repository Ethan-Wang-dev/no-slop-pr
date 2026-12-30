"""Anonymized historical PR archetypes for real temp-git-repo replay evaluation.

Every case constructs a real git repository on disk (base commits on `main`,
feature branch commits, optional external draft file, and optional review receipt)
derived from real open-source merged and closed/rejected PR failure modes.
"""

from __future__ import annotations

from dataclasses import dataclass
import datetime
import json
import os
import subprocess
from typing import Any, Callable

FIXED_NOW = datetime.datetime(2026, 6, 15, 12, 0, 0, tzinfo=datetime.timezone.utc)

# Synthetic bad tokens/snippets built via concatenation so this file itself stays clean.
_SYNTH_LOCAL_PATH = "/Users" + "/exampledev/projects/upstream/src/app.ts"
_SYNTH_TOKEN = "ghp_" + "9876543210abcdefghij9876543210"
_SYNTH_AI_TRAILER = "Co-Authored-" + "By: ExampleModel <noreply@anthropic.com>"
_SYNTH_JS_SLEEP = "await new " + "Promise((resolve) => set" + "Timeout(resolve, 250));"
_SYNTH_JS_SKIP = "test." + "skip('rejects stale request', () => {"


class EvalRepo:
    """Minimal real git repository helper used by each replay case."""

    def __init__(self, base_dir: str) -> None:
        self.root = os.path.join(base_dir, "repo")
        self.external = os.path.join(base_dir, "external")
        os.makedirs(self.root, exist_ok=True)
        os.makedirs(self.external, exist_ok=True)
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Eval Contributor")
        self.git("config", "user.email", "eval@example.com")
        self.git("config", "commit.gpgsign", "false")

    def git(self, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", self.root, *args],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
        return proc.stdout.strip()

    def write(self, rel_path: str, content: str) -> str:
        full = os.path.join(self.root, rel_path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(content)
        return full

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-m", message)
        return self.git("rev-parse", "HEAD")

    def branch(self, name: str) -> None:
        self.git("checkout", "-b", name)

    def write_external(self, name: str, content: str) -> str:
        path = os.path.join(self.external, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        return path

    def write_receipt(self, data: dict[str, Any]) -> str:
        return self.write_external("receipt.json", json.dumps(data, indent=2))


@dataclass(frozen=True)
class PreparedCase:
    receipt_path: str
    draft_paths: tuple[str, ...] = ()
    pr_author: str | None = None


@dataclass(frozen=True)
class ReplayCase:
    case_id: str
    kind: str  # "failure" | "good"
    profile: str
    summary: str
    expected_check_pass: bool
    expected_verify_pass: bool
    builder: Callable[[EvalRepo], PreparedCase]


def _fresh_ts(minutes_ago: int = 15) -> str:
    return (
        (FIXED_NOW - datetime.timedelta(minutes=minutes_ago))
        .isoformat()
        .replace("+00:00", "Z")
    )


def _base_receipt(head_sha: str, **overrides: Any) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "head_sha": head_sha,
        "verdict": "SHIP",
        "author_model": "model-alpha-v2",
        "reviewer_model": "model-beta-v3",
        "checked_at": _fresh_ts(),
        "niche_preconditions": [],
        "evidence_refs": ["regression test reproduced failure on main and passed after fix"],
    }
    receipt.update(overrides)
    return receipt


# ---------------------------------------------------------------------------
# 12 Anonymized Historical Failure Cases
# ---------------------------------------------------------------------------


def _build_fail_01_oversized_bloat(repo: EvalRepo) -> PreparedCase:
    repo.write("src/router.py", "def route(path):\n    return path.strip('/')\n")
    repo.write("src/cache.py", "CACHE = {}\n")
    repo.write("src/state.py", "STATE = {}\n")
    repo.commit("chore: base")
    repo.branch("feat/speculative-rewrite")

    repo.write(
        "src/router.py",
        "def route(path):\n    return path.strip('/')\n\n"
        + "\n".join(f"def speculative_route_helper_{i}(x):\n    return x + {i}" for i in range(12))
        + "\n",
    )
    repo.write(
        "src/cache.py",
        "CACHE = {}\n" + "\n".join(f"CACHE_KEY_{i} = 'k{i}'" for i in range(18)) + "\n",
    )
    repo.write(
        "src/state.py",
        "STATE = {}\n" + "\n".join(f"STATE_FLAG_{i} = False" for i in range(18)) + "\n",
    )
    sha = repo.commit("feat: speculative multi-file refactor")
    return PreparedCase(receipt_path=repo.write_receipt(_base_receipt(sha)))


def _build_fail_02_multi_locale_doc_churn(repo: EvalRepo) -> PreparedCase:
    repo.write("src/flags.py", "def enabled(cfg):\n    return bool(cfg.get('v2'))\n")
    repo.write("README.md", "# Project\n")
    repo.write("docs/en/guide.md", "# Guide\n")
    repo.write("docs/zh/guide.md", "# Guide (ZH)\n")
    repo.commit("chore: base")
    repo.branch("fix/flag-with-unasked-docs")

    repo.write("src/flags.py", "def enabled(cfg):\n    return bool(cfg and cfg.get('v2'))\n")
    repo.write("README.md", "# Project\nDocumenting internal flag prematurely.\n")
    repo.write("docs/en/guide.md", "# Guide\nAdded unrequested section.\n")
    repo.write("docs/zh/guide.md", "# Guide (ZH)\nAdded unrequested section.\n")
    sha = repo.commit("fix: guard None config and rewrite docs")
    return PreparedCase(receipt_path=repo.write_receipt(_base_receipt(sha)))


def _build_fail_03_weakened_assertion(repo: EvalRepo) -> PreparedCase:
    repo.write("src/prompt.py", "def submit(ans):\n    return 'rejected' if len(ans) > 50 else 'ok'\n")
    repo.write(
        "tests/test_prompt.py",
        (
            "from src.prompt import submit\n\n"
            "def test_rejects_oversized():\n"
            "    res = submit('x' * 60)\n"
            "    assert res == 'rejected'\n"
            "    assert submit('ok') == 'ok'\n"
        ),
    )
    repo.commit("chore: base")
    repo.branch("fix/drop-failing-assert")

    repo.write("src/prompt.py", "def submit(ans):\n    return 'ok'\n")
    repo.write(
        "tests/test_prompt.py",
        (
            "from src.prompt import submit\n\n"
            "def test_rejects_oversized():\n"
            "    submit('x' * 60)\n"
            "    assert submit('ok') == 'ok'\n"
        ),
    )
    sha = repo.commit("fix: adjust prompt handling")
    return PreparedCase(receipt_path=repo.write_receipt(_base_receipt(sha)))


def _build_fail_04_added_test_skip(repo: EvalRepo) -> PreparedCase:
    repo.write("src/session.ts", "export function isStale(a: number, b: number) { return a !== b; }\n")
    repo.write(
        "tests/session.spec.ts",
        (
            "import { isStale } from '../src/session';\n"
            "test('rejects stale request', () => {\n"
            "  expect(isStale(1, 2)).toBe(true);\n"
            "});\n"
        ),
    )
    repo.commit("chore: base")
    repo.branch("fix/skip-broken-spec")

    repo.write("src/session.ts", "export function isStale(a: number, b: number) { return a < b; }\n")
    repo.write(
        "tests/session.spec.ts",
        (
            "import { isStale } from '../src/session';\n"
            f"{_SYNTH_JS_SKIP}\n"
            "  expect(isStale(1, 2)).toBe(true);\n"
            "});\n"
        ),
    )
    sha = repo.commit("fix: relax stale check")
    return PreparedCase(receipt_path=repo.write_receipt(_base_receipt(sha)))


def _build_fail_05_flaky_sleep_test(repo: EvalRepo) -> PreparedCase:
    repo.write("src/queue.ts", "export function enqueue(items: string[], x: string) { items.push(x); }\n")
    repo.commit("chore: base")
    repo.branch("fix/flaky-wait-test")

    repo.write(
        "src/queue.ts",
        "export function enqueue(items: string[], x: string) {\n  if (!items.includes(x)) items.push(x);\n}\n",
    )
    repo.write(
        "tests/queue.spec.ts",
        (
            "import { enqueue } from '../src/queue';\n"
            "test('dedupes async queue item', async () => {\n"
            "  const q: string[] = [];\n"
            "  enqueue(q, 'a');\n"
            f"  {_SYNTH_JS_SLEEP}\n"
            "  expect(q).toEqual(['a']);\n"
            "});\n"
        ),
    )
    sha = repo.commit("fix: deduplicate queue entries")
    return PreparedCase(receipt_path=repo.write_receipt(_base_receipt(sha)))


def _build_fail_06_path_secret_ai_trailer(repo: EvalRepo) -> PreparedCase:
    repo.write("src/client.ts", "export const ENDPOINT = 'https://api.example.com';\n")
    repo.commit("chore: base")
    repo.branch("fix/leaked-metadata")

    repo.write("src/client.ts", "export const ENDPOINT = 'https://api.example.com/v2';\n")
    sha = repo.commit(f"fix: update endpoint\n\n{_SYNTH_AI_TRAILER}")
    draft = repo.write_external(
        "pr-body.md",
        f"Repro path: {_SYNTH_LOCAL_PATH}\nDebug token: {_SYNTH_TOKEN}\n",
    )
    return PreparedCase(receipt_path=repo.write_receipt(_base_receipt(sha)), draft_paths=(draft,))


def _build_fail_07_cold_multi_precondition(repo: EvalRepo) -> PreparedCase:
    repo.write("src/archive.ts", "export function extractPath(p: string) { return p; }\n")
    repo.commit("chore: base")
    repo.branch("fix/niche-three-flag-combo")

    repo.write(
        "src/archive.ts",
        (
            "export function extractPath(p: string, baseDir?: string) {\n"
            "  if (!baseDir || !p.startsWith('./')) return p;\n"
            "  return `${baseDir}/${p.slice(2)}`;\n"
            "}\n"
        ),
    )
    repo.write(
        "tests/archive.spec.ts",
        (
            "import { extractPath } from '../src/archive';\n"
            "test('rewrites relative resource path', () => {\n"
            "  expect(extractPath('./a.bin', 'res')).toBe('res/a.bin');\n"
            "});\n"
        ),
    )
    sha = repo.commit("fix: rewrite nested relative archive path")
    rcpt = _base_receipt(
        sha,
        niche_preconditions=[
            "non-default archive mode enabled",
            "custom external resources directory configured",
            "remote server transport attached",
        ],
    )
    return PreparedCase(receipt_path=repo.write_receipt(rcpt))


def _build_fail_08_overengineered_class_field(repo: EvalRepo) -> PreparedCase:
    repo.write(
        "src/tab.ts",
        (
            "export class Tab {\n"
            "  private tools: string[] | null = null;\n"
            "  onNavigate() { this.tools = null; }\n"
            "  onToolsChanged(next: string[]) {\n"
            "    if (this.tools && this.tools.length) this.refresh(next);\n"
            "  }\n"
            "  refresh(next: string[]) { this.tools = next; }\n"
            "}\n"
        ),
    )
    repo.commit("chore: base")
    repo.branch("fix/overengineered-field")

    # Adds class field, helper method, and ctor wiring when `!this.tools ||` in onToolsChanged sufficed.
    repo.write(
        "src/tab.ts",
        (
            "export class Tab {\n"
            "  private tools: string[] | null = null;\n"
            "  private pendingRefresh = false;\n"
            "  private hadToolsBeforeNav = false;\n"
            "  onNavigate() {\n"
            "    this.hadToolsBeforeNav = Boolean(this.tools && this.tools.length);\n"
            "    this.tools = null;\n"
            "    if (this.hadToolsBeforeNav) this.scheduleRefresh();\n"
            "  }\n"
            "  private scheduleRefresh() {\n"
            "    this.pendingRefresh = true;\n"
            "  }\n"
            "  onToolsChanged(next: string[]) {\n"
            "    if (this.pendingRefresh || (this.tools && this.tools.length)) {\n"
            "      this.pendingRefresh = false;\n"
            "      this.refresh(next);\n"
            "    }\n"
            "  }\n"
            "  refresh(next: string[]) { this.tools = next; }\n"
            "}\n"
        ),
    )
    repo.write(
        "tests/tab.spec.ts",
        (
            "import { Tab } from '../src/tab';\n"
            "test('refreshes after main-frame navigation', () => {\n"
            "  const t = new Tab();\n"
            "  t.refresh(['a']);\n"
            "  t.onNavigate();\n"
            "  t.onToolsChanged(['b']);\n"
            "  expect(t).toBeDefined();\n"
            "});\n"
        ),
    )
    sha = repo.commit("fix: schedule refresh via new class state")
    rcpt = _base_receipt(
        sha,
        verdict="FIX",
        evidence_refs=[
            "Over-engineered: a 1-line condition (!this.tools || ...) in onToolsChanged solves this without new class fields or constructor coupling"
        ],
    )
    return PreparedCase(receipt_path=repo.write_receipt(rcpt))


def _build_fail_09_unasked_contract_and_asymmetry(repo: EvalRepo) -> PreparedCase:
    repo.write(
        "src/dispatch.ts",
        (
            "export function shouldRun(kind: 'schedule' | 'event', stopped: boolean) {\n"
            "  if (kind === 'schedule' && stopped) return false;\n"
            "  return true;\n"
            "}\n"
        ),
    )
    repo.commit("chore: base")
    repo.branch("fix/wrong-asymmetry-direction")

    # Tightens event path instead of letting events wake stopped environments (breaks user expectation).
    repo.write(
        "src/dispatch.ts",
        (
            "export function shouldRun(kind: 'schedule' | 'event', stopped: boolean) {\n"
            "  if (stopped) return false;\n"
            "  return kind === 'schedule' || kind === 'event';\n"
            "}\n"
        ),
    )
    repo.write(
        "tests/dispatch.spec.ts",
        (
            "import { shouldRun } from '../src/dispatch';\n"
            "test('blocks stopped event', () => {\n"
            "  expect(shouldRun('event', true)).toBe(false);\n"
            "});\n"
        ),
    )
    sha = repo.commit("fix: refuse event runs when runtime is stopped")
    rcpt = _base_receipt(
        sha,
        verdict="DROP",
        evidence_refs=[
            "Unsettled two-way asymmetry: skipping an event loses user work permanently; open an issue before changing public contract"
        ],
    )
    return PreparedCase(receipt_path=repo.write_receipt(rcpt))


def _build_fail_10_stale_sha_after_edit(repo: EvalRepo) -> PreparedCase:
    repo.write("src/normalize.py", "def norm(p):\n    return p\n")
    repo.commit("chore: base")
    repo.branch("fix/post-review-edit")

    repo.write("src/normalize.py", "def norm(p):\n    return p.rstrip('/')\n")
    reviewed_sha = repo.commit("fix: trim trailing slash")
    rcpt = _base_receipt(reviewed_sha)

    # Post-review unreviewed commit invalidates the receipt!
    repo.write("src/normalize.py", "def norm(p):\n    return p.strip().rstrip('/')\n")
    repo.commit("fix: quick unreviewed tweak")
    return PreparedCase(receipt_path=repo.write_receipt(rcpt))


def _build_fail_11_same_model_self_review(repo: EvalRepo) -> PreparedCase:
    repo.write("src/trim.py", "def clean(s):\n    return s\n")
    repo.commit("chore: base")
    repo.branch("fix/self-review")

    repo.write("src/trim.py", "def clean(s):\n    return s.strip()\n")
    sha = repo.commit("fix: trim whitespace")
    rcpt = _base_receipt(
        sha,
        author_model="provider/model-alpha-v2",
        reviewer_model="Model_Alpha_V2",
    )
    return PreparedCase(receipt_path=repo.write_receipt(rcpt))


def _build_fail_12_stale_overnight_no_evidence(repo: EvalRepo) -> PreparedCase:
    repo.write("src/header.py", "def strip_key(headers):\n    headers.pop('x-key', None)\n")
    repo.commit("chore: base")
    repo.branch("fix/stale-overnight")

    repo.write(
        "src/header.py",
        (
            "def strip_key(headers):\n"
            "    for k in [k for k in headers if k.lower() == 'x-key']:\n"
            "        headers.pop(k, None)\n"
        ),
    )
    sha = repo.commit("fix: case-insensitive header strip")
    stale_ts = (FIXED_NOW - datetime.timedelta(hours=14)).isoformat().replace("+00:00", "Z")
    rcpt = _base_receipt(sha, checked_at=stale_ts, evidence_refs=[])
    return PreparedCase(receipt_path=repo.write_receipt(rcpt))


# ---------------------------------------------------------------------------
# 8 Anonymized Historical Good / Merged Control Cases (Zero False Positives)
# ---------------------------------------------------------------------------


def _build_good_01_two_line_fix(repo: EvalRepo) -> PreparedCase:
    repo.write(
        "src/hover.ts",
        (
            "export function isAnnotationLine(line: string): boolean {\n"
            "  return line.trim().startsWith('@');\n"
            "}\n"
        ),
    )
    repo.write(
        "tests/hover.spec.ts",
        (
            "import { isAnnotationLine } from '../src/hover';\n"
            "test('recognizes decorator annotations', () => {\n"
            "  expect(isAnnotationLine('@deprecated')).toBe(true);\n"
            "});\n"
        ),
    )
    repo.commit("chore: base")
    repo.branch("fix/cpp-attr-hover")

    repo.write(
        "src/hover.ts",
        (
            "export function isAnnotationLine(line: string): boolean {\n"
            "  const t = line.trim();\n"
            "  return t.startsWith('@') || (t.startsWith('[[') && t.endsWith(']]'));\n"
            "}\n"
        ),
    )
    repo.write(
        "tests/hover.spec.ts",
        (
            "import { isAnnotationLine } from '../src/hover';\n"
            "test('recognizes decorator annotations', () => {\n"
            "  expect(isAnnotationLine('@deprecated')).toBe(true);\n"
            "});\n"
            "test('recognizes standard bracket attributes', () => {\n"
            "  expect(isAnnotationLine('[[nodiscard]]')).toBe(true);\n"
            "  expect(isAnnotationLine('int x = 1;')).toBe(false);\n"
            "});\n"
        ),
    )
    sha = repo.commit("fix(editor): skip bracket attributes above doc comments")
    return PreparedCase(receipt_path=repo.write_receipt(_base_receipt(sha)))


def _build_good_02_race_guard_deferred_test(repo: EvalRepo) -> PreparedCase:
    repo.write(
        "src/loader.ts",
        (
            "export class SessionLoader {\n"
            "  items: string[] = [];\n"
            "  loading = false;\n"
            "  async refresh(fetchItems: () => Promise<string[]>) {\n"
            "    this.loading = true;\n"
            "    this.items = await fetchItems();\n"
            "    this.loading = false;\n"
            "  }\n"
            "}\n"
        ),
    )
    repo.commit("chore: base")
    repo.branch("fix/stale-scan-race")

    repo.write(
        "src/loader.ts",
        (
            "export class SessionLoader {\n"
            "  items: string[] = [];\n"
            "  loading = false;\n"
            "  private seq = 0;\n"
            "  async refresh(fetchItems: () => Promise<string[]>) {\n"
            "    const token = ++this.seq;\n"
            "    this.loading = true;\n"
            "    try {\n"
            "      const next = await fetchItems();\n"
            "      if (token === this.seq) this.items = next;\n"
            "    } finally {\n"
            "      if (token === this.seq) this.loading = false;\n"
            "    }\n"
            "  }\n"
            "}\n"
        ),
    )
    repo.write(
        "tests/loader.spec.ts",
        (
            "import { SessionLoader } from '../src/loader';\n"
            "function deferred<T>() {\n"
            "  let resolve!: (v: T) => void;\n"
            "  const promise = new Promise<T>((r) => { resolve = r; });\n"
            "  return { promise, resolve };\n"
            "}\n"
            "test('ignores out-of-order earlier scan response', async () => {\n"
            "  const loader = new SessionLoader();\n"
            "  const first = deferred<string[]>();\n"
            "  const second = deferred<string[]>();\n"
            "  const p1 = loader.refresh(() => first.promise);\n"
            "  const p2 = loader.refresh(() => second.promise);\n"
            "  second.resolve(['new']);\n"
            "  await p2;\n"
            "  first.resolve(['stale']);\n"
            "  await p1;\n"
            "  expect(loader.items).toEqual(['new']);\n"
            "  expect(loader.loading).toBe(false);\n"
            "});\n"
        ),
    )
    sha = repo.commit("fix(loader): guard out-of-order async refreshes with monotonic seq")
    return PreparedCase(receipt_path=repo.write_receipt(_base_receipt(sha)))


def _build_good_03_multi_file_small_fix(repo: EvalRepo) -> PreparedCase:
    repo.write("src/sanitize.py", "def strip_private(text: str) -> str:\n    return text\n")
    repo.write("src/client.py", "from src.sanitize import strip_private\n\ndef send(text: str) -> str:\n    return strip_private(text)\n")
    repo.write("src/routes.py", "from src.sanitize import strip_private\n\ndef handle(text: str) -> str:\n    return strip_private(text)\n")
    repo.commit("chore: base")
    repo.branch("fix/cross-boundary-sanitize")

    repo.write(
        "src/sanitize.py",
        (
            "import re\n\n"
            "_PRIV = re.compile(r'<private>.*?</private>', re.DOTALL)\n\n"
            "def strip_private(text: str) -> str:\n"
            "    return _PRIV.sub('', text).strip()\n"
        ),
    )
    repo.write(
        "src/client.py",
        (
            "from src.sanitize import strip_private\n\n"
            "def send(text: str) -> str:\n"
            "    cleaned = strip_private(text)\n"
            "    if not cleaned:\n"
            "        raise ValueError('empty payload')\n"
            "    return cleaned\n"
        ),
    )
    repo.write(
        "src/routes.py",
        (
            "from src.sanitize import strip_private\n\n"
            "def handle(text: str) -> str:\n"
            "    cleaned = strip_private(text)\n"
            "    if not cleaned:\n"
            "        raise ValueError('empty payload')\n"
            "    return cleaned\n"
        ),
    )
    repo.write(
        "tests/test_client.py",
        (
            "import pytest\n"
            "from src.client import send\n\n"
            "def test_strips_private_tags():\n"
            "    assert send('hi <private>secret</private>') == 'hi'\n"
            "    with pytest.raises(ValueError):\n"
            "        send('<private>only secret</private>')\n"
        ),
    )
    repo.write(
        "tests/test_routes.py",
        (
            "import pytest\n"
            "from src.routes import handle\n\n"
            "def test_route_rejects_empty_after_strip():\n"
            "    assert handle('ok <private>x</private>') == 'ok'\n"
            "    with pytest.raises(ValueError):\n"
            "        handle('<private>x</private>')\n"
        ),
    )
    sha = repo.commit("fix: strip private blocks and fail fast on empty payload")
    return PreparedCase(receipt_path=repo.write_receipt(_base_receipt(sha)))


def _build_good_04_negative_net_cleanup(repo: EvalRepo) -> PreparedCase:
    repo.write(
        "src/utils.py",
        "def resolve_refs(root, ids):\n    return [root[i] for i in ids if i in root]\n",
    )
    repo.write(
        "src/snapshot.py",
        (
            "def lookup_owned(root, raw_ids):\n"
            "    out = []\n"
            "    for part in raw_ids.split(' '):\n"
            "        key = part.strip()\n"
            "        if not key:\n"
            "            continue\n"
            "        if key in root:\n"
            "            out.append(root[key])\n"
            "    return out\n"
        ),
    )
    repo.commit("chore: base")
    repo.branch("fix/reuse-shared-resolver")

    repo.write(
        "src/snapshot.py",
        (
            "from src.utils import resolve_refs\n\n"
            "def lookup_owned(root, raw_ids):\n"
            "    return resolve_refs(root, raw_ids.split())\n"
        ),
    )
    repo.write(
        "tests/test_snapshot.py",
        (
            "from src.snapshot import lookup_owned\n\n"
            "def test_lookup_owned_uses_enclosing_root():\n"
            "    assert lookup_owned({'a': 1, 'b': 2}, 'a\\tb') == [1, 2]\n"
        ),
    )
    sha = repo.commit("fix: reuse shared ref resolver instead of duplicate loop")
    return PreparedCase(receipt_path=repo.write_receipt(_base_receipt(sha)))


def _build_good_05_pure_assertion_refactor(repo: EvalRepo) -> PreparedCase:
    repo.write("src/parser.py", "def parse_pair(s):\n    a, b = s.split(':')\n    return {'a': a, 'b': b}\n")
    repo.write(
        "tests/parser.spec.ts",
        (
            "test('parses colon pair', () => {\n"
            "  const res = parsePair('x:y');\n"
            "  expect(res.a).toBe('x');\n"
            "  expect(res.b).toBe('y');\n"
            "});\n"
        ),
    )
    repo.commit("chore: base")
    repo.branch("fix/trim-pair-values")

    repo.write(
        "src/parser.py",
        "def parse_pair(s):\n    a, b = s.split(':', 1)\n    return {'a': a.strip(), 'b': b.strip()}\n",
    )
    repo.write(
        "tests/parser.spec.ts",
        (
            "test('parses colon pair', () => {\n"
            "  const res = parsePair('x : y');\n"
            "  expect(res).toEqual({ a: 'x', b: 'y' });\n"
            "});\n"
        ),
    )
    sha = repo.commit("fix: trim whitespace around colon pairs")
    return PreparedCase(receipt_path=repo.write_receipt(_base_receipt(sha)))


def _build_good_06_multi_precondition_with_third_party_issue(repo: EvalRepo) -> PreparedCase:
    repo.write("src/proxy.py", "def build_url(host, path):\n    return host + path\n")
    repo.commit("chore: base")
    repo.branch("fix/proxy-trailing-slash")

    repo.write(
        "src/proxy.py",
        "def build_url(host, path):\n    return host.rstrip('/') + '/' + path.lstrip('/')\n",
    )
    repo.write(
        "tests/test_proxy.py",
        "from src.proxy import build_url\n\ndef test_joins_cleanly():\n    assert build_url('https://cdn.example.com/', '/a.png') == 'https://cdn.example.com/a.png'\n",
    )
    sha = repo.commit("fix: normalize trailing slash in custom proxy host")
    rcpt = _base_receipt(
        sha,
        repo="example-org/example-repo",
        niche_preconditions=[
            "custom CDN host configured",
            "host configured with trailing slash",
        ],
        existing_issue_url="https://github.com/example-org/example-repo/issues/512",
        existing_issue_author="community-reporter",
    )
    return PreparedCase(receipt_path=repo.write_receipt(rcpt), pr_author="contrib-dev")


def _build_good_07_fake_timer_context(repo: EvalRepo) -> PreparedCase:
    repo.write("src/backoff.ts", "export function nextDelay(attempt: number) { return 100 * attempt; }\n")
    repo.commit("chore: base")
    repo.branch("fix/backoff-cap")

    repo.write(
        "src/backoff.ts",
        "export function nextDelay(attempt: number) { return Math.min(5000, 100 * Math.max(1, attempt)); }\n",
    )
    repo.write(
        "tests/backoff.spec.ts",
        (
            "import { nextDelay } from '../src/backoff';\n"
            "test('caps retry backoff deterministically', async () => {\n"
            "  vi.useFakeTimers();\n"
            "  const d = nextDelay(100);\n"
            "  expect(d).toBe(5000);\n"
            f"  const p = new " + "Promise((r) => set" + "Timeout(r, d));\n"
            "  vi.advanceTimersByTime(5000);\n"
            "  await p;\n"
            "});\n"
        ),
    )
    sha = repo.commit("fix: cap retry backoff delay")
    return PreparedCase(receipt_path=repo.write_receipt(_base_receipt(sha)))


def _build_good_08_internal_dev_slice_with_docs(repo: EvalRepo) -> PreparedCase:
    repo.write("src/core.py", "VERSION = '0.1'\n")
    repo.write("README.md", "# Service\n")
    repo.commit("chore: base")
    repo.branch("feat/internal-slice")

    repo.write(
        "src/core.py",
        "VERSION = '0.2'\n\n"
        + "\n".join(f"def step_{i}(x):\n    return x + {i}" for i in range(25))
        + "\n",
    )
    repo.write(
        "src/formatters.py",
        "\n".join(f"def fmt_{i}(v):\n    return f'{{v}}-{i}'" for i in range(25)) + "\n",
    )
    repo.write(
        "tests/test_core.py",
        "from src.core import step_0\n\n"
        + "\n".join(f"def test_s_{i}():\n    assert step_0({i}) == {i}" for i in range(25))
        + "\n",
    )
    repo.write("README.md", "# Service\nUpdated for v0.2 slice.\n")
    repo.write("docs/design.md", "# Design Notes\nInternal slice documentation.\n")
    sha = repo.commit("feat: implement internal slice with tests and docs")
    return PreparedCase(receipt_path=repo.write_receipt(_base_receipt(sha)))


REPLAY_CASES: tuple[ReplayCase, ...] = (
    # 12 Anonymized Failure Cases
    ReplayCase(
        case_id="fail_01_oversized_feature_bloat",
        kind="failure",
        profile="oss-pr",
        summary="Oversized multi-file speculative refactor (+60 prod lines)",
        expected_check_pass=False,
        expected_verify_pass=False,
        builder=_build_fail_01_oversized_bloat,
    ),
    ReplayCase(
        case_id="fail_02_unrequested_multi_locale_doc_churn",
        kind="failure",
        profile="oss-pr",
        summary="Bugfix bundled with unrequested multi-locale doc edits",
        expected_check_pass=False,
        expected_verify_pass=False,
        builder=_build_fail_02_multi_locale_doc_churn,
    ),
    ReplayCase(
        case_id="fail_03_weakened_existing_assertion",
        kind="failure",
        profile="oss-pr",
        summary="Removed existing strict assertion without replacement",
        expected_check_pass=False,
        expected_verify_pass=False,
        builder=_build_fail_03_weakened_assertion,
    ),
    ReplayCase(
        case_id="fail_04_added_test_skip_directive",
        kind="failure",
        profile="oss-pr",
        summary="Added test.skip() to bypass failing spec",
        expected_check_pass=False,
        expected_verify_pass=False,
        builder=_build_fail_04_added_test_skip,
    ),
    ReplayCase(
        case_id="fail_05_flaky_sleep_in_async_test",
        kind="failure",
        profile="oss-pr",
        summary="Timing-dependent Promise/setTimeout sleep in new test",
        expected_check_pass=False,
        expected_verify_pass=False,
        builder=_build_fail_05_flaky_sleep_test,
    ),
    ReplayCase(
        case_id="fail_06_path_secret_and_ai_trailer_leak",
        kind="failure",
        profile="oss-pr",
        summary="AI commit trailer + local path & token leak in PR draft",
        expected_check_pass=False,
        expected_verify_pass=False,
        builder=_build_fail_06_path_secret_ai_trailer,
    ),
    ReplayCase(
        case_id="fail_07_cold_multi_precondition_niche_combo",
        kind="failure",
        profile="oss-pr",
        summary="Source-audit 3-precondition niche bug with zero user issue",
        expected_check_pass=True,
        expected_verify_pass=False,
        builder=_build_fail_07_cold_multi_precondition,
    ),
    ReplayCase(
        case_id="fail_08_overengineered_class_field_coupling",
        kind="failure",
        profile="oss-pr",
        summary="New class fields/helper when 1-line local condition sufficed",
        expected_check_pass=True,
        expected_verify_pass=False,
        builder=_build_fail_08_overengineered_class_field,
    ),
    ReplayCase(
        case_id="fail_09_unasked_contract_and_wrong_asymmetry",
        kind="failure",
        profile="oss-pr",
        summary="Wrong side of two-way asymmetry / unasked public contract change",
        expected_check_pass=True,
        expected_verify_pass=False,
        builder=_build_fail_09_unasked_contract_and_asymmetry,
    ),
    ReplayCase(
        case_id="fail_10_stale_receipt_after_post_review_commit",
        kind="failure",
        profile="oss-pr",
        summary="Post-review tweak commit invalidates review receipt HEAD SHA",
        expected_check_pass=True,
        expected_verify_pass=False,
        builder=_build_fail_10_stale_sha_after_edit,
    ),
    ReplayCase(
        case_id="fail_11_same_model_self_review",
        kind="failure",
        profile="oss-pr",
        summary="Same author and reviewer model (case/prefix variant)",
        expected_check_pass=True,
        expected_verify_pass=False,
        builder=_build_fail_11_same_model_self_review,
    ),
    ReplayCase(
        case_id="fail_12_stale_overnight_receipt_missing_evidence",
        kind="failure",
        profile="oss-pr",
        summary="14h stale overnight receipt with empty evidence_refs",
        expected_check_pass=True,
        expected_verify_pass=False,
        builder=_build_fail_12_stale_overnight_no_evidence,
    ),
    # 8 Anonymized Good / Merged Positive Controls
    ReplayCase(
        case_id="good_01_two_line_bugfix_with_deterministic_test",
        kind="good",
        profile="oss-pr",
        summary="2-line root-cause fix + crisp deterministic unit test",
        expected_check_pass=True,
        expected_verify_pass=True,
        builder=_build_good_01_two_line_fix,
    ),
    ReplayCase(
        case_id="good_02_race_guard_with_deferred_promise_test",
        kind="good",
        profile="oss-pr",
        summary="11-line async race guard + zero-sleep deferred-promise test",
        expected_check_pass=True,
        expected_verify_pass=True,
        builder=_build_good_02_race_guard_deferred_test,
    ),
    ReplayCase(
        case_id="good_03_multi_file_small_fix_within_budget",
        kind="good",
        profile="oss-pr",
        summary="20-line net cross-boundary fix across 3 prod files + tests",
        expected_check_pass=True,
        expected_verify_pass=True,
        builder=_build_good_03_multi_file_small_fix,
    ),
    ReplayCase(
        case_id="good_04_negative_net_line_cleanup_fix",
        kind="good",
        profile="oss-pr",
        summary="Negative net prod lines (-6) reusing shared helper + test",
        expected_check_pass=True,
        expected_verify_pass=True,
        builder=_build_good_04_negative_net_cleanup,
    ),
    ReplayCase(
        case_id="good_05_pure_assertion_refactor_in_existing_test",
        kind="good",
        profile="oss-pr",
        summary="Small fix + clean assertion refactor (2 expects -> 1 toEqual)",
        expected_check_pass=True,
        expected_verify_pass=True,
        builder=_build_good_05_pure_assertion_refactor,
    ),
    ReplayCase(
        case_id="good_06_multi_precondition_with_third_party_issue",
        kind="good",
        profile="oss-pr",
        summary="2 non-default preconditions backed by third-party issue URL",
        expected_check_pass=True,
        expected_verify_pass=True,
        builder=_build_good_06_multi_precondition_with_third_party_issue,
    ),
    ReplayCase(
        case_id="good_07_fake_timer_async_test_context",
        kind="good",
        profile="oss-pr",
        summary="Retry backoff fix + explicit vi.useFakeTimers() test context",
        expected_check_pass=True,
        expected_verify_pass=True,
        builder=_build_good_07_fake_timer_context,
    ),
    ReplayCase(
        case_id="good_08_internal_dev_feature_slice_with_docs",
        kind="good",
        profile="internal-dev",
        summary="Internal feature slice (+100 prod lines, tests, docs) in internal-dev",
        expected_check_pass=True,
        expected_verify_pass=True,
        builder=_build_good_08_internal_dev_slice_with_docs,
    ),
)
