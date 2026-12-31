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


def _loads(text: str) -> Any:
    try:
        return json.loads(text, object_pairs_hook=_unique_object)
    except RecursionError as exc:
        raise ValueError("JSON nested too deeply") from exc


def _parse_message(raw: str) -> list[Any]:
    """Whole text, else the one outermost {...} span, else ```json fences (last first)."""
    for cand in (raw, raw[raw.find("{"):raw.rfind("}") + 1]):
        try:
            return [_loads(cand)]
        except ValueError:
            pass
    parts = _FENCE_RE.split(raw)  # [outside, fence, outside, fence, ..., outside]
    for chunk in "\n".join(parts[::2]).split("{")[1:]:
        name, closed, _ = chunk.partition("}")
        if not closed or not name.isidentifier():  # only {placeholder} is prose
            raise ValueError("malformed or ambiguous JSON outside ```json fences")
    if len(parts) == 1:
        raise ValueError("no JSON object found")
    return [_loads(fence) for fence in reversed(parts[1::2])]  # any bad fence raises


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
    """Parse one agent message from raw stdout, a CLI envelope, or a JSONL event stream."""
    raw = text.strip()
    if not raw:
        raise AgentError("Agent returned empty output; expected a JSON object")
    try:
        # Not splitlines(): U+2028/U+2029/U+0085 are legal inside JSON strings.
        events = [_loads(line) for line in raw.split("\n") if line.strip()]
    except ValueError:
        events = []
    if len(events) > 1 and all(isinstance(e, dict) and isinstance(e.get("type"), str) for e in events):
        if texts := [t for e in events for t in _unwrap_envelope_texts(e)]:
            raw = texts[-1]  # final message only; never fall back to an earlier one
    try:
        parsed = _parse_message(raw)
    except ValueError as exc:
        raise AgentError(f"Agent output is not valid JSON ({exc}); output starts with {raw[:120]!r}") from exc
    expanded = list(parsed)
    for obj in parsed:
        for inner in _unwrap_envelope_texts(obj):
            try:
                expanded.extend(_parse_message(inner))
            except ValueError:
                pass  # envelope alone lacks the required fields, so select_json_object raises
    return expanded


def select_json_object(text: str, required_fields: Sequence[str]) -> dict[str, Any]:
    """Pick the single parsed JSON object matching `required_fields`, failing closed on conflicts."""
    parsed = extract_json_objects(text)
    hits = [d for d in parsed if isinstance(d, dict) and any(k in d for k in required_fields)]
    if any(d != hits[0] for d in hits[1:]):
        raise AgentError("Agent output contains conflicting JSON objects")
    data = hits[0] if hits else parsed[0]
    if not isinstance(data, dict):
        raise AgentError(f"Agent JSON must be an object, got {type(data).__name__}")
    if missing := [k for k in required_fields if k not in data]:
        raise AgentError(f"Agent JSON missing required field(s): {', '.join(missing)}")
    return data


def validate_string_list_fields(data: dict[str, Any], fields: Sequence[str]) -> None:
    """Validate that each named field in `data` is a list of strings."""
    for key in fields:
        if not isinstance(data[key], list) or not all(isinstance(x, str) for x in data[key]):
            raise AgentError(f"Agent JSON field {key!r} must be a list of strings")
