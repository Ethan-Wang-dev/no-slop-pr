"""Starter config, pre-push hook, bundled Agent Skill, and workflow snippet installer (`no-slop-pr init`)."""

from __future__ import annotations

import argparse
from importlib import resources
import os
import stat
import sys

from no_slop_pr.config import DEFAULT_CONFIG_FILENAME, ConfigError, render_config_yaml
from no_slop_pr.git_ops import GitError, get_hook_path, get_repo_root, is_inside_repo
from no_slop_pr.prompts import AGENT_WORKFLOW_BLOCK

DEFAULT_SKILL_DIR = os.path.join(".agents", "skills", "no-slop-pr")
SKILL_REL_FILES = (
    "SKILL.md",
    "references/bug-discovery-and-triage.md",
    "references/minimal-fix-and-tests.md",
)

_FALLBACK_HOOK = (
    "#!/usr/bin/env sh\nset -eu\n[ \"${NO_SLOP_PR_SKIP:-0}\" = \"1\" ] && exit 0\n"
    "HEAD_SHA=\"$(git rev-parse HEAD 2>/dev/null || true)\"\nRUN=0\n"
    "while read -r ref sha _ _; do\n  case \"$sha\" in ''|0000000000000000000000000000000000000000|0000000000000000000000000000000000000000000000000000000000000000) continue ;; esac\n"
    "  case \"$ref\" in refs/tags/*) continue ;; esac\n  [ \"$sha\" = \"$HEAD_SHA\" ] && RUN=1\ndone\n"
    "[ \"$RUN\" = \"0\" ] && exit 0\n"
    "command -v no-slop-pr >/dev/null 2>&1 && exec no-slop-pr check\nexec python3 -m no_slop_pr check\n"
)


def _repo_checkout_root() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


def _load_hook_template() -> str:
    candidate = os.path.join(_repo_checkout_root(), "hooks", "pre-push.example")
    try:
        with open(candidate, "r", encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return _FALLBACK_HOOK


def load_bundled_skill_files() -> list[tuple[str, str]]:
    """Load bundled Agent Skill files from package data (wheel) or source checkout."""
    try:
        pkg_root = resources.files("no_slop_pr").joinpath("_skill_data")
        loaded: list[tuple[str, str]] = []
        for rel in SKILL_REL_FILES:
            node = pkg_root.joinpath(*rel.split("/"))
            if not node.is_file():
                loaded = []
                break
            loaded.append((rel, node.read_text(encoding="utf-8")))
        if len(loaded) == len(SKILL_REL_FILES):
            return loaded
    except (OSError, ModuleNotFoundError, AttributeError):
        pass

    src_root = os.path.join(_repo_checkout_root(), "skills", "no-slop-pr")
    loaded = []
    for rel in SKILL_REL_FILES:
        full = os.path.join(src_root, *rel.split("/"))
        if not os.path.isfile(full):
            raise ConfigError(f"Bundled skill file not found: {rel}")
        try:
            with open(full, "r", encoding="utf-8") as fh:
                loaded.append((rel, fh.read()))
        except OSError as exc:
            raise ConfigError(f"Unable to read bundled skill file {rel}: {exc}") from exc
    return loaded


def _check_safe_dir_chain(base: str | None, target_dir: str, subdirs: set[str]) -> None:
    """Refuse symlinked or non-directory components inside the target skill directory tree."""
    to_check: list[str] = []
    if base is not None:
        rel_parts = os.path.relpath(target_dir, base).split(os.sep)
        cur = base
        for part in rel_parts:
            cur = os.path.join(cur, part)
            to_check.append(cur)
    else:
        to_check.append(target_dir)
    for sub in sorted(subdirs):
        if sub:
            cur = target_dir
            for part in sub.split("/"):
                cur = os.path.join(cur, part)
                to_check.append(cur)
    for d in dict.fromkeys(to_check):
        if os.path.islink(d):
            raise ConfigError(f"Refusing to follow symlinked directory in skill path: {d}")
        if os.path.exists(d) and not os.path.isdir(d):
            raise ConfigError(f"Skill directory path component is not a directory: {d}")


def _resolve_skill_dir(repo_arg: str, raw_skill_dir: str | None) -> tuple[str, str | None]:
    if raw_skill_dir is not None:
        if not raw_skill_dir.strip() or "\x00" in raw_skill_dir:
            raise ConfigError(f"Invalid --skill-dir {raw_skill_dir!r}: expected a non-empty path")
        expanded = os.path.expanduser(raw_skill_dir)
        if os.path.isabs(expanded):
            return os.path.normpath(expanded), None
        repo_root = get_repo_root(repo_arg)
        candidate = os.path.normpath(os.path.join(repo_root, expanded))
        if not is_inside_repo(repo_root, candidate) or candidate == repo_root:
            raise ConfigError(
                f"--skill-dir relative path {raw_skill_dir!r} escapes repository root; pass an explicit absolute path to install outside the repo"
            )
        return candidate, repo_root
    repo_root = get_repo_root(repo_arg)
    return os.path.join(repo_root, DEFAULT_SKILL_DIR), repo_root


def _run_init(args: argparse.Namespace) -> int:
    if args.skill_dir is not None and not args.skill:
        raise ConfigError("--skill-dir requires --skill")

    write_config = not (args.hook_only or args.skill or args.agent)
    write_hook = args.hook or args.hook_only
    targets: list[tuple[str, str, bool]] = []

    if write_config or write_hook:
        repo_root = get_repo_root(args.repo)
        if write_config:
            targets.append((os.path.join(repo_root, DEFAULT_CONFIG_FILENAME), render_config_yaml(args.profile), False))
        if write_hook:
            targets.append((get_hook_path(repo_root, "pre-push"), _load_hook_template(), True))

    if args.skill:
        skill_dir, anchor_root = _resolve_skill_dir(args.repo, args.skill_dir)
        skill_files = load_bundled_skill_files()
        subdirs = {os.path.dirname(rel) for rel, _ in skill_files if os.path.dirname(rel)}
        _check_safe_dir_chain(anchor_root, skill_dir, subdirs)
        for rel, content in skill_files:
            dest = os.path.normpath(os.path.join(skill_dir, *rel.split("/")))
            if not is_inside_repo(skill_dir, dest):
                raise ConfigError(f"Bundled skill path escapes target directory: {rel}")
            targets.append((dest, content, False))

    conflicts = [path for path, _, _ in targets if os.path.lexists(path) and not args.force]
    if conflicts:
        for path in conflicts:
            print(f"Refusing to overwrite existing file: {path} (pass --force to overwrite)", file=sys.stderr)
        return 1

    for path, content, make_exec in targets:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if os.path.islink(path):
                os.unlink(path)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(content)
            if make_exec:
                os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except OSError as exc:
            raise ConfigError(f"Unable to write {path}: {exc}") from exc
        print(f"Wrote {path}")

    if args.agent:
        sys.stdout.write(AGENT_WORKFLOW_BLOCK)
    return 0


def run_init_command(args: argparse.Namespace) -> int:
    try:
        return _run_init(args)
    except (ConfigError, GitError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
