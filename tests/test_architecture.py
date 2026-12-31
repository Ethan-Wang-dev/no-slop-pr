"""Architecture fitness tests: acyclic 3-layer DAG, zero third-party imports, and single-source wheel packaging."""

from __future__ import annotations

import ast
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import tests.helpers  # noqa: F401 - ensures src/ is on sys.path

from no_slop_pr.checks import classify_file
from no_slop_pr.commands import init as init_mod
from no_slop_pr.config import ConfigError

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC_PKG_ROOT = REPO_ROOT / "src" / "no_slop_pr"

LAYER_0_MODULES = frozenset({
    "no_slop_pr",
    "no_slop_pr.models",
    "no_slop_pr.git_ops",
    "no_slop_pr.config",
    "no_slop_pr.prompts",
})
LAYER_1_ROOTS = frozenset({
    "no_slop_pr.checks",
    "no_slop_pr.verify",
    "no_slop_pr.agent_runner",
    "no_slop_pr.formatting",
    "no_slop_pr.intake",
    "no_slop_pr.pipeline",
})
LAYER_2_ROOTS = frozenset({
    "no_slop_pr.cli",
    "no_slop_pr.__main__",
    "no_slop_pr.commands",
})


def _discover_package_modules() -> dict[str, pathlib.Path]:
    modules: dict[str, pathlib.Path] = {}
    for py_file in sorted(SRC_PKG_ROOT.rglob("*.py")):
        rel = py_file.relative_to(SRC_PKG_ROOT.parent).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts.pop()
        modules[".".join(parts)] = py_file
    return modules


def _layer_of(mod: str) -> int:
    if mod in LAYER_0_MODULES:
        return 0
    if any(mod == root or mod.startswith(f"{root}.") for root in LAYER_1_ROOTS):
        return 1
    if any(mod == root or mod.startswith(f"{root}.") for root in LAYER_2_ROOTS):
        return 2
    raise AssertionError(f"Unclassified module in src/no_slop_pr/: {mod}")


def _resolve_relative_module(current_mod: str, is_pkg: bool, level: int, target: str | None) -> str:
    pkg_parts = current_mod.split(".") if is_pkg else current_mod.split(".")[:-1]
    up = level - 1
    if up > len(pkg_parts):
        raise AssertionError(f"Invalid relative import level={level} in {current_mod}")
    base = pkg_parts[: len(pkg_parts) - up]
    if target:
        base.extend(target.split("."))
    return ".".join(base)


def _extract_imports(mod_name: str, path: pathlib.Path, known_mods: set[str]) -> tuple[set[str], set[str], list[tuple[int, str]]]:
    """Return `(internal_edges, top_level_external_names, local_internal_imports)` across the entire AST."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    is_pkg = path.name == "__init__.py"
    top_level_nodes = set(tree.body)

    internal: set[str] = set()
    top_externals: set[str] = set()
    local_internal: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        is_local = node not in top_level_nodes
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name
                top_externals.add(name.split(".", 1)[0])
                if name == "no_slop_pr" or name.startswith("no_slop_pr."):
                    target = name if name in known_mods else name.rsplit(".", 1)[0]
                    if target in known_mods:
                        internal.add(target)
                        if is_local:
                            local_internal.append((node.lineno, target))
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                base = _resolve_relative_module(mod_name, is_pkg, node.level, node.module)
            else:
                base = node.module or ""
                if base:
                    top_externals.add(base.split(".", 1)[0])
            if base == "no_slop_pr" or base.startswith("no_slop_pr."):
                non_submodule_alias = False
                for alias in node.names:
                    candidate = f"{base}.{alias.name}"
                    if candidate in known_mods:
                        internal.add(candidate)
                        if is_local:
                            local_internal.append((node.lineno, candidate))
                    else:
                        non_submodule_alias = True
                if (non_submodule_alias or not node.names) and base in known_mods:
                    internal.add(base)
                    if is_local:
                        local_internal.append((node.lineno, base))

    return internal, top_externals, local_internal


def _find_cycle(graph: dict[str, set[str]]) -> list[str] | None:
    color: dict[str, int] = {m: 0 for m in graph}
    stack: list[str] = []

    def dfs(u: str) -> list[str] | None:
        color[u] = 1
        stack.append(u)
        for v in sorted(graph[u]):
            if v not in color:
                continue
            if color[v] == 1:
                idx = stack.index(v)
                return stack[idx:] + [v]
            if color[v] == 0:
                cyc = dfs(v)
                if cyc is not None:
                    return cyc
        stack.pop()
        color[u] = 2
        return None

    for node in sorted(graph):
        if color[node] == 0:
            cyc = dfs(node)
            if cyc is not None:
                return cyc
    return None


class TestArchitectureFitness(unittest.TestCase):
    def setUp(self) -> None:
        self.modules = _discover_package_modules()
        self.known = set(self.modules)
        self.graph: dict[str, set[str]] = {}
        self.externals: dict[str, set[str]] = {}
        self.local_internals: dict[str, list[tuple[int, str]]] = {}
        for mod, path in self.modules.items():
            edges, ext, local_imp = _extract_imports(mod, path, self.known)
            self.graph[mod] = edges
            self.externals[mod] = ext
            self.local_internals[mod] = local_imp

    def test_zero_circular_imports_and_no_local_internal_imports(self) -> None:
        cycle = _find_cycle(self.graph)
        self.assertIsNone(cycle, f"Circular import detected: {' -> '.join(cycle or ())}")
        local_violations = {m: locs for m, locs in self.local_internals.items() if locs}
        self.assertEqual(local_violations, {}, f"Unexpected function-body internal imports: {local_violations}")

    def test_strict_three_layer_dag(self) -> None:
        violations: list[str] = []
        for src, targets in sorted(self.graph.items()):
            src_layer = _layer_of(src)
            for dst in sorted(targets):
                dst_layer = _layer_of(dst)
                if dst_layer > src_layer:
                    violations.append(f"L{src_layer} {src} -> L{dst_layer} {dst}")
        self.assertEqual(violations, [], f"Layer boundary violations: {violations}")
        self.assertNotIn("no_slop_pr.commands.review", self.graph["no_slop_pr.commands.triage"])
        self.assertNotIn("no_slop_pr.commands.triage", self.graph["no_slop_pr.commands.review"])
        self.assertNotIn("no_slop_pr.agent_runner", self.graph["no_slop_pr.formatting"])
        self.assertEqual(_layer_of("no_slop_pr.commands.run"), 2)
        for mod in self.modules:
            if mod == "no_slop_pr.intake" or mod.startswith("no_slop_pr.intake."):
                self.assertEqual(_layer_of(mod), 1)
            if mod == "no_slop_pr.pipeline" or mod.startswith("no_slop_pr.pipeline."):
                self.assertEqual(_layer_of(mod), 1)
        for required_l1 in (
            "no_slop_pr.pipeline.hydrate",
            "no_slop_pr.pipeline.handoff",
            "no_slop_pr.pipeline.usage",
        ):
            self.assertIn(required_l1, self.modules)
            self.assertEqual(_layer_of(required_l1), 1)

    def test_all_src_modules_classify_as_prod(self) -> None:
        misclassified = [
            (rel, kind)
            for py_file in sorted(SRC_PKG_ROOT.rglob("*.py"))
            if (kind := classify_file(rel := py_file.relative_to(REPO_ROOT).as_posix())) != "prod"
        ]
        self.assertEqual(misclassified, [], f"Production modules misclassified by classify_file: {misclassified}")

    def test_zero_third_party_imports(self) -> None:
        allowed = set(sys.stdlib_module_names) | {"__future__", "no_slop_pr"}
        violations: dict[str, list[str]] = {}
        for mod, tops in sorted(self.externals.items()):
            bad = sorted(tops - allowed)
            if bad:
                violations[mod] = bad
        self.assertEqual(violations, {}, f"Third-party imports found in src/no_slop_pr: {violations}")


class TestSingleSourcePackaging(unittest.TestCase):
    def test_pyproject_declares_all_subpackages_and_hook_skill_data(self) -> None:
        pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        for expected in (
            '"no_slop_pr.checks"',
            '"no_slop_pr.commands"',
            '"no_slop_pr.intake"',
            '"no_slop_pr.pipeline"',
            '"no_slop_pr._skill_data"',
            '"no_slop_pr._skill_data.references"',
            '"no_slop_pr._hook_data"',
            '"no_slop_pr._hook_data" = "hooks"',
            '"no_slop_pr._hook_data" = ["pre-push.example"]',
            '"no_slop_pr._skill_data" = "skills/no-slop-pr"',
        ):
            self.assertIn(expected, pyproject_text)
        self.assertFalse(hasattr(init_mod, "_FALLBACK_HOOK"))
        self.assertFalse(hasattr(init_mod, "SKILL_REL_FILES"))

    def test_hook_and_skill_data_match_canonical_sources_byte_for_byte(self) -> None:
        canonical_hook = (REPO_ROOT / "hooks" / "pre-push.example").read_bytes()
        self.assertEqual(init_mod.load_hook_template().encode("utf-8"), canonical_hook)

        skills_root = REPO_ROOT / "skills" / "no-slop-pr"
        canonical_skills = {
            p.relative_to(skills_root).as_posix(): p.read_bytes()
            for p in sorted(skills_root.rglob("*.md"))
        }
        source_loaded = init_mod.load_bundled_skill_files()
        self.assertEqual([rel for rel, _ in source_loaded], sorted(canonical_skills))
        self.assertEqual({rel: body.encode("utf-8") for rel, body in source_loaded}, canonical_skills)

        # Simulate wheel-installed package layout (`no_slop_pr/_hook_data` + `no_slop_pr/_skill_data`)
        with tempfile.TemporaryDirectory(prefix="no-slop-pr-pkg-") as tmp:
            pkg_root = pathlib.Path(tmp) / "no_slop_pr"
            shutil.copytree(REPO_ROOT / "hooks", pkg_root / "_hook_data")
            shutil.copytree(skills_root, pkg_root / "_skill_data")
            with mock.patch("no_slop_pr.commands.init.resources.files", return_value=pkg_root):
                self.assertEqual(init_mod.load_hook_template().encode("utf-8"), canonical_hook)
                wheel_loaded = init_mod.load_bundled_skill_files()
                self.assertEqual([rel for rel, _ in wheel_loaded], sorted(canonical_skills))
                self.assertEqual({rel: body.encode("utf-8") for rel, body in wheel_loaded}, canonical_skills)

    def test_dynamic_skill_loader_refuses_symlinks_in_source_and_allows_wheel_symlinks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="no-slop-pr-sym-") as tmp:
            root = pathlib.Path(tmp)
            outside = root / "outside.md"
            outside.write_text("# external\n", encoding="utf-8")

            # Source checkout loader must refuse symlinks (both files and dirs)
            src_skill = root / "src_skill"
            src_skill.mkdir()
            (src_skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            os.symlink(outside, src_skill / "escape.md")
            with self.assertRaises(ConfigError):
                init_mod._collect_source_md(str(src_skill))

            # Installed wheel package data must allow symlink-mode installs (e.g. uv cache symlinks)
            pkg_root = root / "wheel_pkg" / "no_slop_pr"
            wheel_skill = pkg_root / "_skill_data"
            wheel_hook = pkg_root / "_hook_data"
            wheel_skill.mkdir(parents=True)
            wheel_hook.mkdir(parents=True)
            outside_hook = root / "outside-hook"
            outside_hook.write_text("#!/usr/bin/env sh\nexit 0\n", encoding="utf-8")
            os.symlink(outside, wheel_skill / "SKILL.md")
            os.symlink(outside_hook, wheel_hook / "pre-push.example")
            with mock.patch("no_slop_pr.commands.init.resources.files", return_value=pkg_root):
                self.assertEqual(init_mod.load_bundled_skill_files(), [("SKILL.md", "# external\n")])
                self.assertEqual(init_mod.load_hook_template(), "#!/usr/bin/env sh\nexit 0\n")


if __name__ == "__main__":
    unittest.main()
