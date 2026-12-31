"""External agent CLI runner, adapter registry, and JSON extraction (Layer 1)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Any, Callable, Sequence

from no_slop_pr.git_ops import GIT_ENV_STRIP, diff_worktree_snapshots, is_inside_repo, worktree_snapshot
from no_slop_pr.models import TRUST_NOTE, AgentError
from no_slop_pr.prompts import GEMINI_INSTRUCTION
from no_slop_pr.verify import extract_model_family

PROMPT_FILE_TOKEN = "{prompt_file}"
SENSITIVE_ENV_VARS: frozenset[str] = frozenset({
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "NPM_TOKEN",
    "PYPI_API_TOKEN",
})
GIT_HOOK_ENV_VARS: frozenset[str] = GIT_ENV_STRIP

_FENCE_RE = re.compile(r"```json[ \t]*\r?\n(.*?)```", re.DOTALL | re.IGNORECASE)
_ISSUE_URL_RE = re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+)/issues/\d+$", re.ASCII)
_JSON_WS_RE = re.compile(r"[ \t\n\r]*")
_OBJECT_START_RE = re.compile(r'\{(?=[ \t\n\r]*")')
_UNDECODED = object()


@dataclass(frozen=True)
class Adapter:
    name: str
    binary: str
    family: str
    argv: Callable[[str | None, str | None], list[str]]


@dataclass(frozen=True)
class AgentExecResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    duration_s: float


ADAPTERS: dict[str, Adapter] = {
    "claude": Adapter(
        "claude",
        "claude",
        "claude",
        lambda m, _inst=None: [
            "claude", "-p", "--output-format", "json", "--permission-mode", "plan", "--no-session-persistence",
            "--disallowedTools", "Edit,Write,NotebookEdit,Bash", *(["--model", m] if m else []),
        ],
    ),
    "codex": Adapter(
        "codex",
        "codex",
        "openai",
        lambda m, _inst=None: ["codex", "exec", "--json", "--sandbox", "read-only", *(["-m", m] if m else []), "-"],
    ),
    "gemini": Adapter(
        "gemini",
        "gemini",
        "gemini",
        lambda m, inst=None: [
            "gemini", "--output-format", "json", *(["-m", m] if m else []), "-p",
            inst if inst is not None else GEMINI_INSTRUCTION,
        ],
    ),
}
CODING_ADAPTERS: dict[str, Adapter] = {
    "claude": Adapter(
        "claude",
        "claude",
        "claude",
        lambda m, _inst=None: [
            "claude", "-p", "--output-format", "json", "--no-session-persistence", "--permission-mode", "acceptEdits",
            *(["--model", m] if m else []),
        ],
    ),
    "codex": Adapter(
        "codex",
        "codex",
        "openai",
        lambda m, _inst=None: ["codex", "exec", "--json", "--full-auto", *(["-m", m] if m else []), "-"],
    ),
    "gemini": Adapter(
        "gemini",
        "gemini",
        "gemini",
        lambda m, _inst=None: [
            "gemini", "--output-format", "json", "-p", "", "--approval-mode", "auto_edit",
            *(["-m", m] if m else []),
        ],
    ),
}
AGENT_CHOICES = ("auto", *ADAPTERS, "custom")


def _resolve_from_registry(
    registry: dict[str, Adapter],
    agent: str,
    cmd: str | None,
    model: str | None,
    avoid_model: str | None = None,
    *,
    instruction: str | None = None,
) -> tuple[str, list[str]]:
    if model is not None and (not model or model.startswith("-") or any(c.isspace() for c in model)):
        raise AgentError(f"Invalid --model {model!r}: expected a non-empty model id without whitespace or a leading '-'")
    if agent == "custom":
        try:
            argv = shlex.split(cmd or "")
        except ValueError as exc:
            raise AgentError(f"Invalid --cmd quoting: {exc}") from exc
        if not argv:
            raise AgentError("--agent custom requires a non-empty --cmd")
        return "custom", argv
    if cmd:
        raise AgentError("--cmd is only valid with --agent custom")
    known_families = {a.family for a in registry.values()}
    model_fam = extract_model_family(model) if model else ""
    if agent != "auto":
        adapter = registry[agent]
        if model_fam and model_fam in known_families and model_fam != adapter.family:
            raise AgentError(
                f"Model {model!r} (family {model_fam!r}) is incompatible with agent {agent!r} (family {adapter.family!r})"
            )
        if not shutil.which(adapter.binary):
            raise AgentError(f"Agent CLI {adapter.binary!r} not found on PATH")
        return agent, adapter.argv(model, instruction)
    found = [a for a in registry.values() if shutil.which(a.binary)]
    if not found:
        raise AgentError(f"No agent CLI found on PATH (tried {', '.join(registry)}); install one or pass --agent custom --cmd '...'")
    if model_fam and model_fam in known_families:
        matched = next((a for a in found if a.family == model_fam), None)
        if matched is None:
            wanted = next(a for a in registry.values() if a.family == model_fam)
            raise AgentError(
                f"Model {model!r} requires agent CLI {wanted.binary!r} (family {model_fam!r}), "
                f"which was not found on PATH; install {wanted.binary!r} or pass --agent custom --cmd '...'"
            )
        return matched.name, matched.argv(model, instruction)
    avoid_fam = extract_model_family(avoid_model) if avoid_model else ""
    chosen = next((a for a in found if a.family != avoid_fam), found[0])
    return chosen.name, chosen.argv(model, instruction)


def resolve_agent(
    agent: str,
    cmd: str | None,
    model: str | None,
    author_model: str | None = None,
    *,
    instruction: str | None = None,
) -> tuple[str, list[str]]:
    """Return `(adapter_name, argv)` for read-only agents; untrusted data never enters argv."""
    return _resolve_from_registry(ADAPTERS, agent, cmd, model, author_model, instruction=instruction)


def resolve_coding_agent(
    agent: str,
    cmd: str | None,
    model: str | None,
    *,
    avoid_model: str | None = None,
) -> tuple[str, list[str]]:
    """Return `(adapter_name, argv)` for controlled read-write coding agents in an isolated worktree."""
    return _resolve_from_registry(CODING_ADAPTERS, agent, cmd, model, avoid_model)


def validate_issue_url(url: str) -> str:
    """Return the `<owner>/<repo>` slug of a GitHub issue URL."""
    if not (m := _ISSUE_URL_RE.fullmatch(url)):
        raise AgentError(f"Invalid --issue-url {url!r}: expected https://github.com/<owner>/<repo>/issues/<number>")
    return m.group(1)


def require_tmp_outside(repo_root: str, hint: str) -> None:
    if is_inside_repo(repo_root, tmp := os.path.realpath(tempfile.gettempdir())):
        raise AgentError(f"System temp dir {tmp} is inside the repository worktree; {hint}")


def _tail(text: str) -> str:
    return " | ".join(text.strip().splitlines()[-5:])[-500:]


def _decode_partial(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def _signal_process_group(pgid: int, signum: int) -> bool:
    """Signal a process group; return False once it no longer exists."""
    try:
        os.killpg(pgid, signum)
    except OSError:
        return False
    return True


def _wait_process_group_gone(proc: subprocess.Popen[str], timeout_s: float) -> bool:
    """Poll until the child's process group is empty or the timeout elapses."""
    deadline = time.monotonic() + timeout_s
    while True:
        proc.poll()
        if not _signal_process_group(proc.pid, 0):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)


def _terminate_process_group(proc: subprocess.Popen[str], grace_s: float = 0.3) -> None:
    """Stop the child's process group, including members that outlive the leader."""
    if os.name != "posix":
        if proc.poll() is None:
            proc.kill()
        return
    gone = False
    try:
        _signal_process_group(proc.pid, signal.SIGTERM)
        gone = _wait_process_group_gone(proc, grace_s)
    finally:
        if not gone:
            _signal_process_group(proc.pid, signal.SIGKILL)
            _wait_process_group_gone(proc, 1.0)


def _reap_surviving_process_group(proc: subprocess.Popen[str], grace_s: float = 0.15) -> None:
    """Stop background processes left behind by a child that already exited."""
    if os.name != "posix" or not _signal_process_group(proc.pid, 0):
        return
    _terminate_process_group(proc, grace_s=grace_s)


def run_process_captured(
    argv: list[str],
    *,
    cwd: str,
    timeout: int,
    stdin_text: str = "",
    env_overrides: dict[str, str] | None = None,
    strip_sensitive_env: bool = False,
    reap_group: bool = False,
) -> AgentExecResult:
    """Run a subprocess in its own process group, cleanly killing children on timeout or interrupt."""
    env = dict(os.environ)
    if strip_sensitive_env:
        blocked = SENSITIVE_ENV_VARS | GIT_HOOK_ENV_VARS
        env = {key: value for key, value in env.items() if key.upper() not in blocked}
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    if env_overrides:
        env.update(env_overrides)
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=os.name == "posix",
        )
    except FileNotFoundError as exc:
        raise AgentError(f"Agent CLI not found: {argv[0]!r}") from exc
    except OSError as exc:
        raise AgentError(f"Failed to start agent CLI {argv[0]!r}: {exc}") from exc

    try:
        out, err = proc.communicate(stdin_text, timeout=timeout)
        if reap_group:
            _reap_surviving_process_group(proc)
        return AgentExecResult(
            exit_code=proc.returncode,
            stdout=out,
            stderr=err,
            timed_out=False,
            duration_s=round(time.monotonic() - started, 3),
        )
    except subprocess.TimeoutExpired as exc:
        partial_out = _decode_partial(exc.stdout)
        partial_err = _decode_partial(exc.stderr)
        _terminate_process_group(proc)
        try:
            rest_out, rest_err = proc.communicate(timeout=2.0)
            final_out = (
                rest_out
                if (not partial_out or (rest_out or "").startswith(partial_out))
                else partial_out + (rest_out or "")
            )
            final_err = (
                rest_err
                if (not partial_err or (rest_err or "").startswith(partial_err))
                else partial_err + (rest_err or "")
            )
        except (OSError, ValueError, subprocess.TimeoutExpired):
            final_out, final_err = partial_out, partial_err
        return AgentExecResult(
            exit_code=-1,
            stdout=final_out or "",
            stderr=final_err or "",
            timed_out=True,
            duration_s=round(time.monotonic() - started, 3),
        )
    except BaseException:
        _terminate_process_group(proc)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        try:
            proc.wait(timeout=0.5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        raise


def run_local_command(
    command: str,
    cwd: str,
    timeout: int,
    *,
    strip_sensitive_env: bool = False,
    reap_group: bool = False,
    env_overrides: dict[str, str] | None = None,
) -> AgentExecResult:
    """Execute a local verification/repro shell command inside `cwd` with process-group timeout cleanup."""
    cleaned = command.strip()
    if not cleaned:
        raise AgentError("Local command must be non-empty")
    argv = ["/bin/sh", "-c", cleaned] if os.name == "posix" else ["cmd", "/c", cleaned]
    return run_process_captured(
        argv,
        cwd=cwd,
        timeout=timeout,
        stdin_text="",
        strip_sensitive_env=strip_sensitive_env,
        reap_group=reap_group,
        env_overrides=env_overrides,
    )


def run_coding_agent(
    adapter: str,
    argv: list[str],
    prompt: str,
    worktree_path: str,
    timeout: int,
    *,
    env_overrides: dict[str, str] | None = None,
) -> AgentExecResult:
    """Run a controlled read-write coding agent inside an isolated worktree, returning structured results."""
    if adapter == "custom" and any(PROMPT_FILE_TOKEN in tok for tok in argv):
        require_tmp_outside(worktree_path, f"set TMPDIR to a directory outside the repo to use {PROMPT_FILE_TOKEN}")
        try:
            fd, path = tempfile.mkstemp(prefix="no-slop-pr-prompt-", suffix=".txt")
        except OSError as exc:
            raise AgentError(f"Cannot create prompt file: {exc}") from exc
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(prompt)
            replaced = [tok.replace(PROMPT_FILE_TOKEN, path) for tok in argv]
            return run_process_captured(
                replaced,
                cwd=worktree_path,
                timeout=timeout,
                stdin_text="",
                env_overrides=env_overrides,
            )
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
    return run_process_captured(
        argv,
        cwd=worktree_path,
        timeout=timeout,
        stdin_text=prompt,
        env_overrides=env_overrides,
    )


def _run_agent_captured(argv: list[str], prompt: str, cwd: str, timeout: int) -> AgentExecResult:
    res = run_process_captured(argv, cwd=cwd, timeout=timeout, stdin_text=prompt)
    if res.timed_out:
        raise AgentError(
            f"Agent CLI {argv[0]!r} timed out after {timeout}s",
            stdout=res.stdout,
            stderr=res.stderr,
            duration_s=res.duration_s,
        )
    if res.exit_code != 0:
        err_tail, out_tail = _tail(res.stderr), _tail(res.stdout)  # some CLIs (e.g. "Not logged in") report errors on stdout
        parts = [*([f"stderr: {err_tail}"] if err_tail else []), *([f"stdout: {out_tail}"] if out_tail and len(err_tail) < 200 else [])]
        raise AgentError(
            f"Agent CLI {argv[0]!r} exited with code {res.exit_code}: {' | '.join(parts) or '(no output)'}",
            stdout=res.stdout,
            stderr=res.stderr,
            duration_s=res.duration_s,
        )
    return res


def run_agent(argv: list[str], prompt: str, cwd: str, timeout: int) -> str:
    return _run_agent_captured(argv, prompt, cwd, timeout).stdout


def _run_agent_with_prompt_file_captured(argv: list[str], prompt: str, cwd: str, timeout: int) -> AgentExecResult:
    """Replace `{prompt_file}` in argv tokens with a 0600 temp file holding the prompt (stdin is empty); always deleted."""
    require_tmp_outside(cwd, f"set TMPDIR to a directory outside the repo to use {PROMPT_FILE_TOKEN}")
    try:
        fd, path = tempfile.mkstemp(prefix="no-slop-pr-prompt-", suffix=".txt")
    except OSError as exc:
        raise AgentError(f"Cannot create prompt file: {exc}") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(prompt)
        return _run_agent_captured([tok.replace(PROMPT_FILE_TOKEN, path) for tok in argv], "", cwd, timeout)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def run_agent_with_prompt_file(argv: list[str], prompt: str, cwd: str, timeout: int) -> str:
    """Replace `{prompt_file}` in argv tokens with a 0600 temp file holding the prompt (stdin is empty); always deleted."""
    return _run_agent_with_prompt_file_captured(argv, prompt, cwd, timeout).stdout


def run_readonly_agent_captured(
    adapter: str,
    argv: list[str],
    prompt: str,
    repo_root: str,
    timeout: int,
    *,
    operation: str = "run",
) -> AgentExecResult:
    """Execute an agent CLI read-only returning full stdout/stderr/duration, aborting on worktree mutation."""
    before = worktree_snapshot(repo_root)
    if adapter == "custom" and any(PROMPT_FILE_TOKEN in tok for tok in argv):
        res = _run_agent_with_prompt_file_captured(argv, prompt, repo_root, timeout)
    else:
        res = _run_agent_captured(argv, prompt, repo_root, timeout)
    after = worktree_snapshot(repo_root)
    if changed := diff_worktree_snapshots(before, after):
        raise AgentError(
            f"Agent modified or created files during a read-only {operation}: {', '.join(changed[:4])}",
            stdout=res.stdout,
            stderr=res.stderr,
            duration_s=res.duration_s,
        )
    return res


def run_readonly_agent(
    adapter: str,
    argv: list[str],
    prompt: str,
    repo_root: str,
    timeout: int,
    *,
    operation: str = "run",
) -> str:
    """Execute an agent CLI read-only, aborting if tracked/untracked worktree state changes."""
    return run_readonly_agent_captured(adapter, argv, prompt, repo_root, timeout, operation=operation).stdout


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate object key")
    return obj


def _extract_raw_json_candidates(raw: str) -> tuple[list[Any], str]:
    fences = _FENCE_RE.findall(raw)
    start, end = raw.find("{"), raw.rfind("}")
    parsed: list[Any] = []
    last_err = ""
    for cand in [raw, *reversed(fences), *([raw[start:end + 1]] if 0 <= start < end else [])]:
        try:
            parsed.append(json.loads(cand, object_pairs_hook=_unique_object))
        except (ValueError, RecursionError) as exc:
            last_err = str(exc)
    if not parsed and "\n" in raw:
        # Not splitlines(): U+2028/U+2029/U+0085 are legal inside JSON strings.
        for line in reversed(raw.split("\n")):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    parsed.append(json.loads(s, object_pairs_hook=_unique_object))
                except (ValueError, RecursionError) as exc:
                    last_err = str(exc)
    return parsed, last_err


def _unwrap_envelope_texts(obj: Any) -> list[str]:
    if not isinstance(obj, dict):
        return []
    texts: list[str] = []
    for key in ("result", "response"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            texts.append(val.strip())
    item = obj.get("item")
    if isinstance(item, dict):
        txt = item.get("text")
        if isinstance(txt, str) and txt.strip():
            texts.append(txt.strip())
    return texts


def extract_json_objects(text: str) -> list[Any]:
    """Extract parsed JSON candidates from whole stdout, ```json blocks (last first), JSONL, or CLI envelopes."""
    raw = text.strip()
    if not raw:
        raise AgentError("Agent returned empty output; expected a JSON object")
    parsed, last_err = _extract_raw_json_candidates(raw)
    if not parsed:
        raise AgentError(f"Agent output is not valid JSON ({last_err}); output starts with {raw[:120]!r}")
    expanded = list(parsed)
    for obj in parsed:
        for inner in _unwrap_envelope_texts(obj):
            nested, _ = _extract_raw_json_candidates(inner)
            expanded.extend(nested)
    return expanded


def select_json_object(text: str, required_fields: Sequence[str]) -> dict[str, Any]:
    """Pick the first parsed JSON object containing all `required_fields` (or report missing fields)."""
    parsed = extract_json_objects(text)
    data = next((d for d in parsed if isinstance(d, dict) and all(k in d for k in required_fields)), parsed[0])
    if not isinstance(data, dict):
        raise AgentError(f"Agent JSON must be an object, got {type(data).__name__}")
    if missing := [k for k in required_fields if k not in data]:
        raise AgentError(f"Agent JSON missing required field(s): {', '.join(missing)}")
    return data


def _skip_ws(text: str, pos: int) -> int:
    match = _JSON_WS_RE.match(text, pos)
    return match.end() if match else pos


def _members_before_key(text: str, pos: int, tail_key: str) -> tuple[dict[str, Any], bool]:
    """Decode top-level object members from just after `{`; return `(members, tail_key reached)`."""
    decoder = json.JSONDecoder(object_pairs_hook=_unique_object)
    members: dict[str, Any] = {}
    try:
        while True:
            key, pos = decoder.raw_decode(text, _skip_ws(text, pos))
            pos = _skip_ws(text, pos)
            if not isinstance(key, str) or text[pos:pos + 1] != ":":
                return members, False
            if key in members:
                return members, False
            if key == tail_key:
                return members, True
            members[key] = _UNDECODED  # Stays set if the value below fails to decode.
            members[key], pos = decoder.raw_decode(text, _skip_ws(text, pos + 1))
            pos = _skip_ws(text, pos)
            if text[pos:pos + 1] != ",":
                return members, False
            pos += 1
    except (ValueError, RecursionError):
        return members, False


def _envelope_texts(raw: str) -> list[str]:
    """Return agent text inside parsed CLI envelopes (dict, list of events, or JSONL), latest first."""
    texts: list[str] = []
    for parsed in _extract_raw_json_candidates(raw)[0]:
        entries = reversed(parsed) if isinstance(parsed, list) else (parsed,)
        for entry in entries:
            texts.extend(_unwrap_envelope_texts(entry))
    return texts


def recover_json_prefix(
    text: str, required_fields: Sequence[str], tail_key: str, conflict_key: str = "verdict"
) -> dict[str, Any] | None:
    """Recover object members decoded before a malformed `tail_key` value, or `None`.

    Only the first broken review object is recoverable. A broken tail cannot be told apart from
    sibling output, so a complete review object, a different or missing `conflict_key` value, or a
    `conflict_key` outside every detected object is a conflict.
    """
    decoder = json.JSONDecoder(object_pairs_hook=_unique_object)
    name = re.escape(conflict_key)
    # Quoted key, or a bare key where JSON5 allows one (after `{`, `,`, a comment, or a newline).
    key_re = re.compile(rf"""(?:["']{name}["']|(?:^|[{{,]|\*/)[ \t]*{name})\s*:""", re.MULTILINE)
    has_complete = False
    uncovered_keys = 0
    broken: list[tuple[dict[str, Any], bool]] = []
    for candidate in dict.fromkeys([text, *_envelope_texts(text)]):
        pos = gap = 0
        while match := _OBJECT_START_RE.search(candidate, pos):
            try:
                # Valid objects are skipped whole, so text quoted in their strings is never scanned.
                obj, pos = decoder.raw_decode(candidate, match.start())
                has_complete = has_complete or all(field in obj for field in required_fields)
                uncovered_keys += len(key_re.findall(candidate, gap, match.start()))
                gap = pos
            except (ValueError, RecursionError):
                pos = match.end()
                members, reached = _members_before_key(candidate, pos, tail_key)
                if reached or any(field in members for field in required_fields):
                    broken.append((members, reached and all(field in members for field in required_fields)))
        uncovered_keys += len(key_re.findall(candidate, gap))
    if (has_complete or broken) and uncovered_keys > len(broken):
        raise AgentError("Agent output contains conflicting review objects")
    if not broken:
        return None
    first, recoverable = broken[0]
    expected = first.get(conflict_key)
    if (
        has_complete
        or (len(broken) > 1 and not isinstance(expected, str))
        or any(members.get(conflict_key) != expected for members, _ in broken)
    ):
        raise AgentError("Agent output contains conflicting review objects")
    return first if recoverable else None


def validate_string_list_fields(data: dict[str, Any], fields: Sequence[str]) -> None:
    """Validate that each named field in `data` is a list of strings."""
    for key in fields:
        if not isinstance(data[key], list) or not all(isinstance(x, str) for x in data[key]):
            raise AgentError(f"Agent JSON field {key!r} must be a list of strings")
