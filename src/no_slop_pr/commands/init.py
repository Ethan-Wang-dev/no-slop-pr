"""Starter config, pre-push hook, bundled Agent Skill, and workflow snippet installer (`no-slop-pr init`)."""

from __future__ import annotations

import argparse
from importlib import resources
import os
import stat
import sys
from typing import Any

from no_slop_pr.config import DEFAULT_CONFIG_FILENAME, ConfigError, render_config_yaml
from no_slop_pr.git_ops import GitError, get_hook_path, get_repo_root, is_inside_repo
from no_slop_pr.prompts import AGENT_WORKFLOW_BLOCK

DEFAULT_SKILL_DIR = os.path.join(".agents", "skills", "no-slop-pr")


def _repo_checkout_root() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


def load_hook_template() -> str:
    """Load the canonical pre-push hook template from package data (wheel) or source checkout."""
    try:
        node = resources.files("no_slop_pr").joinpath("_hook_data", "pre-push.example")
        if node.is_file():
            if isinstance(node, os.PathLike) and os.path.islink(os.fspath(node)):
                raise ConfigError("Refusing to follow symlinked pre-push hook template")
            return node.read_text(encoding="utf-8")
    except (OSError, ModuleNotFoundError, AttributeError, TypeError):
        pass

    candidate = os.path.join(_repo_checkout_root(), "hooks", "pre-push.example")
    if os.path.islink(candidate):
        raise ConfigError(f"Refusing to follow symlinked pre-push hook template: {candidate}")
    if not os.path.isfile(candidate):
        raise ConfigError("Bundled pre-push hook template not found: hooks/pre-push.example")
    try:
        with open(candidate, "r", encoding="utf-8") as fh:
            return fh.read()
    except OSError as exc:
        raise ConfigError(f"Unable to read bundled pre-push hook template: {exc}") from exc


def _collect_traversable_md(root: Any) -> list[tuple[str, str]]:
    """Recursively collect `*.md` files under a resource `Traversable` in deterministic sorted order."""
    if not root.is_dir():
        return []
    real_root = os.path.realpath(os.fspath(root)) if isinstance(root, os.PathLike) else None
    if real_root is not None and os.path.islink(os.fspath(root)):
        raise ConfigError("Refusing to follow symlinked bundled skill directory")

    found: list[tuple[str, str]] = []

    def _walk(node: Any, prefix: str) -> None:
        children = sorted(node.iterdir(), key=lambda c: c.name)
        for child in children:
            name = child.name
            if name.startswith(".") or name == "__pycache__":
                continue
            rel = f"{prefix}/{name}" if prefix else name
            if isinstance(child, os.PathLike):
                child_fs = os.fspath(child)
                if os.path.islink(child_fs):
                    raise ConfigError(f"Refusing to follow symlink in bundled skill source: {rel}")
                if real_root is not None and not is_inside_repo(real_root, os.path.realpath(child_fs)):
                    raise ConfigError(f"Bundled skill path escapes package root: {rel}")
            if child.is_dir():
                _walk(child, rel)
            elif child.is_file() and name.endswith(".md"):
                found.append((rel, child.read_text(encoding="utf-8")))

    _walk(root, "")
    found.sort(key=lambda item: item[0])
    return found


def _collect_source_md(src_root: str) -> list[tuple[str, str]]:
    """Recursively collect `*.md` files under a source checkout skill directory safely."""
    if os.path.islink(src_root):
        raise ConfigError(f"Refusing to follow symlinked bundled skill directory: {src_root}")
    if not os.path.isdir(src_root):
        raise ConfigError("Bundled skill directory not found: skills/no-slop-pr")

    real_root = os.path.realpath(src_root)
    found: list[tuple[str, str]] = []

    def _walk(cur_dir: str, prefix: str) -> None:
        try:
            entries = sorted(os.scandir(cur_dir), key=lambda e: e.name)
        except OSError as exc:
            raise ConfigError(f"Unable to read bundled skill directory {cur_dir}: {exc}") from exc
        for entry in entries:
            name = entry.name
            if name.startswith(".") or name == "__pycache__":
                continue
            rel = f"{prefix}/{name}" if prefix else name
            if entry.is_symlink():
                raise ConfigError(f"Refusing to follow symlink in bundled skill source: {rel}")
            if not is_inside_repo(real_root, os.path.realpath(entry.path)):
                raise ConfigError(f"Bundled skill path escapes source root: {rel}")
            if entry.is_dir(follow_symlinks=False):
                _walk(entry.path, rel)
            elif entry.is_file(follow_symlinks=False) and name.endswith(".md"):
                try:
                    with open(entry.path, "r", encoding="utf-8") as fh:
                        found.append((rel, fh.read()))
                except OSError as exc:
                    raise ConfigError(f"Unable to read bundled skill file {rel}: {exc}") from exc

    _walk(src_root, "")
    found.sort(key=lambda item: item[0])
    return found


def load_bundled_skill_files() -> list[tuple[str, str]]:
    """Load bundled Agent Skill `*.md` files from package data (wheel) or source checkout."""
    try:
        pkg_root = resources.files("no_slop_pr").joinpath("_skill_data")
        loaded = _collect_traversable_md(pkg_root)
        if any(rel == "SKILL.md" for rel, _ in loaded):
            return loaded
    except (OSError, ModuleNotFoundError, AttributeError, TypeError):
        pass

    src_root = os.path.join(_repo_checkout_root(), "skills", "no-slop-pr")
    loaded = _collect_source_md(src_root)
    if not any(rel == "SKILL.md" for rel, _ in loaded):
        raise ConfigError("Bundled skill file not found: SKILL.md")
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
            targets.append((get_hook_path(repo_root, "pre-push"), load_hook_template(), True))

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
