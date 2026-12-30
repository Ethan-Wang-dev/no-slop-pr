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
from typing import Any, Callable, Sequence

from no_slop_pr.git_ops import diff_worktree_snapshots, is_inside_repo, worktree_snapshot
from no_slop_pr.models import AgentError
from no_slop_pr.prompts import GEMINI_INSTRUCTION
from no_slop_pr.verify import extract_model_family

TRUST_NOTE = "External CLI output is self-declared by the reviewer model, not cryptographically attested."
PROMPT_FILE_TOKEN = "{prompt_file}"

_FENCE_RE = re.compile(r"```json[ \t]*\r?\n(.*?)```", re.DOTALL | re.IGNORECASE)
_ISSUE_URL_RE = re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+)/issues/\d+$", re.ASCII)


@dataclass(frozen=True)
class Adapter:
    name: str
    binary: str
    family: str
    argv: Callable[[str | None, str | None], list[str]]


ADAPTERS: dict[str, Adapter] = {
    "claude": Adapter(
        "claude",
        "claude",
        "claude",
        lambda m, _inst=None: [
            "claude", "-p", "--permission-mode", "plan", "--no-session-persistence",
            "--disallowedTools", "Edit,Write,NotebookEdit,Bash", *(["--model", m] if m else []),
        ],
    ),
    "codex": Adapter(
        "codex",
        "codex",
        "openai",
        lambda m, _inst=None: ["codex", "exec", "--sandbox", "read-only", *(["-m", m] if m else []), "-"],
    ),
    "gemini": Adapter(
        "gemini",
        "gemini",
        "gemini",
        lambda m, inst=None: ["gemini", *(["-m", m] if m else []), "-p", inst if inst is not None else GEMINI_INSTRUCTION],
    ),
}
AGENT_CHOICES = ("auto", *ADAPTERS, "custom")


def resolve_agent(
    agent: str,
    cmd: str | None,
    model: str | None,
    author_model: str | None = None,
    *,
    instruction: str | None = None,
) -> tuple[str, list[str]]:
    """Return `(adapter_name, argv)`; untrusted data never enters argv (it goes on stdin)."""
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
    if agent != "auto":
        if not shutil.which(ADAPTERS[agent].binary):
            raise AgentError(f"Agent CLI {ADAPTERS[agent].binary!r} not found on PATH")
        return agent, ADAPTERS[agent].argv(model, instruction)
    found = [a for a in ADAPTERS.values() if shutil.which(a.binary)]
    if not found:
        raise AgentError(f"No agent CLI found on PATH (tried {', '.join(ADAPTERS)}); install one or pass --agent custom --cmd '...'")
    author_fam = extract_model_family(author_model) if author_model else ""
    chosen = next((a for a in found if a.family != author_fam), found[0])
    return chosen.name, chosen.argv(model, instruction)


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


def run_agent(argv: list[str], prompt: str, cwd: str, timeout: int) -> str:
    try:
        proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd,
            text=True, encoding="utf-8", errors="replace", start_new_session=os.name == "posix",
        )
    except FileNotFoundError as exc:
        raise AgentError(f"Agent CLI not found: {argv[0]!r}") from exc
    except OSError as exc:
        raise AgentError(f"Failed to start agent CLI {argv[0]!r}: {exc}") from exc
    try:
        out, err = proc.communicate(prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)  # agent CLIs may spawn helpers that hold the pipes open
            else:
                proc.kill()
        except OSError:
            proc.kill()
        proc.communicate()
        raise AgentError(f"Agent CLI {argv[0]!r} timed out after {timeout}s") from None
    if proc.returncode != 0:
        err_tail, out_tail = _tail(err), _tail(out)  # some CLIs (e.g. "Not logged in") report errors on stdout
        parts = [*([f"stderr: {err_tail}"] if err_tail else []), *([f"stdout: {out_tail}"] if out_tail and len(err_tail) < 200 else [])]
        raise AgentError(f"Agent CLI {argv[0]!r} exited with code {proc.returncode}: {' | '.join(parts) or '(no output)'}")
    return out


def run_agent_with_prompt_file(argv: list[str], prompt: str, cwd: str, timeout: int) -> str:
    """Replace `{prompt_file}` in argv tokens with a 0600 temp file holding the prompt (stdin is empty); always deleted."""
    require_tmp_outside(cwd, f"set TMPDIR to a directory outside the repo to use {PROMPT_FILE_TOKEN}")
    try:
        fd, path = tempfile.mkstemp(prefix="no-slop-pr-prompt-", suffix=".txt")
    except OSError as exc:
        raise AgentError(f"Cannot create prompt file: {exc}") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(prompt)
        return run_agent([tok.replace(PROMPT_FILE_TOKEN, path) for tok in argv], "", cwd, timeout)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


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
    before = worktree_snapshot(repo_root)
    if adapter == "custom" and any(PROMPT_FILE_TOKEN in tok for tok in argv):
        output = run_agent_with_prompt_file(argv, prompt, repo_root, timeout)
    else:
        output = run_agent(argv, prompt, repo_root, timeout)
    after = worktree_snapshot(repo_root)
    if changed := diff_worktree_snapshots(before, after):
        raise AgentError(f"Agent modified or created files during a read-only {operation}: {', '.join(changed[:4])}")
    return output


def extract_json_objects(text: str) -> list[Any]:
    """Extract parsed JSON candidates from whole stdout, ```json blocks (last first), or first '{' .. last '}'."""
    raw = text.strip()
    if not raw:
        raise AgentError("Agent returned empty output; expected a JSON object")
    fences = _FENCE_RE.findall(raw)
    start, end = raw.find("{"), raw.rfind("}")
    parsed, last_err = [], ""
    for cand in [raw, *reversed(fences), *([raw[start:end + 1]] if 0 <= start < end else [])]:
        try:
            parsed.append(json.loads(cand))
        except json.JSONDecodeError as exc:
            last_err = str(exc)
    if not parsed:
        raise AgentError(f"Agent output is not valid JSON ({last_err}); output starts with {raw[:120]!r}")
    return parsed


def select_json_object(text: str, required_fields: Sequence[str]) -> dict[str, Any]:
    """Pick the first parsed JSON object containing all `required_fields` (or report missing fields)."""
    parsed = extract_json_objects(text)
    data = next((d for d in parsed if isinstance(d, dict) and all(k in d for k in required_fields)), parsed[0])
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
