"""Unit tests for the standalone CHK-IMPORT-BOUNDARY module."""

from __future__ import annotations

import ast
import json
import sys
import unittest
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest import mock

from no_slop_pr.checks import import_boundary
from no_slop_pr.checks.import_boundary import (
    BoundaryRule,
    ImportBoundaryReport,
    detect_language,
    detect_native_gate_changes,
    detect_rule_relaxations,
    evaluate_import_boundaries,
    extract_imports,
    glob_to_regex,
    matches_any_glob,
    matches_deny_prefix,
    parse_rules_mapping,
    validate_rule,
    validate_rules,
)
from no_slop_pr.git_ops import FileStat
from no_slop_pr.models import Finding, err, notice, warn
from tests.helpers import TempGitRepo


def make_rule(**overrides: Any) -> BoundaryRule:
    values: dict[str, Any] = {
        "rule_id": "guard",
        "from_globs": ("src/**",),
        "deny": ("pkg.internal",),
        "reason": "keep layers acyclic",
    }
    values.update(overrides)
    return BoundaryRule(**values)


def make_stat(path: str, old_path: str | None = None, *, is_binary: bool = False) -> FileStat:
    return FileStat(path=path, old_path=old_path, added=1, deleted=0, is_binary=is_binary)


def evaluate_change(
    rules: Sequence[BoundaryRule],
    base_files: Mapping[str, str],
    head_files: Mapping[str, str],
    stats: Sequence[FileStat] | None = None,
) -> ImportBoundaryReport:
    """Commit base then head file sets and evaluate the change between them."""
    with TempGitRepo() as repo:
        repo.write("README.md", "base\n")
        for path, content in base_files.items():
            repo.write(path, content)
        repo.commit("base")
        base_sha = repo.head_sha()

        repo.write("README.md", "head\n")
        for path in sorted(set(base_files) - set(head_files)):
            repo.delete(path)
        for path, content in head_files.items():
            repo.write(path, content)
        repo.commit("head")

        if stats is None:
            stats = [make_stat(path) for path in head_files]
        return evaluate_import_boundaries(
            str(repo.root), base_sha, repo.head_sha(), rules, stats
        )


def targets_of(path: str, content: str) -> list[str]:
    return [spec.target for spec in extract_imports(path, content)[0]]


def targets_and_lines(path: str, content: str) -> list[tuple[str, int]]:
    return [(spec.target, spec.line) for spec in extract_imports(path, content)[0]]


def codes_of(report: ImportBoundaryReport) -> list[str]:
    return [finding.code for finding in report.findings]


def severity_from(emit: Callable[..., None]) -> str:
    """Return the severity string that a models helper assigns."""
    findings: list[Finding] = []
    emit(findings, "PROBE", "probe")
    return findings[0].severity


class GlobTests(unittest.TestCase):
    def test_double_star_suffix_matches_any_depth(self) -> None:
        self.assertTrue(matches_any_glob("src/a.py", ["src/**"]))
        self.assertTrue(matches_any_glob("src/a/b/c.py", ["src/**"]))
        self.assertFalse(matches_any_glob("lib/src/a.py", ["src/**"]))
        self.assertFalse(matches_any_glob("srcs/a.py", ["src/**"]))

    def test_double_star_prefix_matches_root_and_nested(self) -> None:
        self.assertTrue(matches_any_glob("foo.test.ts", ["**/*.test.ts"]))
        self.assertTrue(matches_any_glob("a/b/foo.test.ts", ["**/*.test.ts"]))
        self.assertFalse(matches_any_glob("a/foo.test.tsx", ["**/*.test.ts"]))

    def test_double_star_in_the_middle_matches_zero_or_more_directories(self) -> None:
        self.assertTrue(matches_any_glob("a/b.py", ["a/**/b.py"]))
        self.assertTrue(matches_any_glob("a/x/y/b.py", ["a/**/b.py"]))
        self.assertFalse(matches_any_glob("a/xb.py", ["a/**/b.py"]))

    def test_single_wildcards_do_not_cross_separators(self) -> None:
        self.assertTrue(glob_to_regex("src/*.py").match("src/a.py"))
        self.assertFalse(glob_to_regex("src/*.py").match("src/a/b.py"))
        self.assertTrue(glob_to_regex("src/?.py").match("src/a.py"))
        self.assertFalse(glob_to_regex("src/?.py").match("src/ab.py"))
        self.assertFalse(glob_to_regex("src?a.py").match("src/a.py"))

    def test_regex_metacharacters_are_literal(self) -> None:
        self.assertFalse(matches_any_glob("src/aXpy", ["src/a.py"]))
        self.assertTrue(matches_any_glob("src/a+(b).py", ["src/a+(b).py"]))

    def test_paths_and_patterns_are_normalized(self) -> None:
        self.assertTrue(matches_any_glob("./src/a.py", ["src/**"]))
        self.assertTrue(matches_any_glob("src/a.py", ["./src/**"]))
        self.assertTrue(matches_any_glob("src\\a\\b.py", ["src/**"]))
        self.assertTrue(matches_any_glob("src/a/b.py", ["src\\**"]))

    def test_no_globs_never_match(self) -> None:
        self.assertFalse(matches_any_glob("src/a.py", []))


class DetectLanguageTests(unittest.TestCase):
    def test_extensions(self) -> None:
        groups = {
            "python": ("a.py", "a.pyi"),
            "go": ("a.go",),
            "js_ts": ("a.js", "a.jsx", "a.mjs", "a.cjs", "a.ts", "a.tsx", "a.mts", "a.cts"),
            "rust": ("a.rs",),
            "unknown": ("a.txt", "Makefile", ".gitignore"),
        }
        for language, paths in groups.items():
            for path in paths:
                with self.subTest(path=path):
                    self.assertEqual(detect_language(f"dir.v1/{path}"), language)


class DenyPrefixTests(unittest.TestCase):
    def assert_matches(self, cases: Sequence[tuple[str, str, str | None, bool]]) -> None:
        for imported, denied, language, expected in cases:
            with self.subTest(imported=imported, denied=denied, language=language):
                self.assertIs(matches_deny_prefix(imported, denied, language), expected)

    def test_python_dotted_segments(self) -> None:
        for language in ("python", None):
            self.assert_matches(
                [
                    ("pkg.sub", "pkg.sub", language, True),
                    ("pkg.sub.x", "pkg.sub", language, True),
                    ("pkg.sub2", "pkg.sub", language, False),
                    ("pkg.sub_x", "pkg.sub", language, False),
                    ("pkg", "pkg.sub", language, False),
                ]
            )

    def test_slash_segments(self) -> None:
        for language in ("go", "js_ts", None):
            self.assert_matches(
                [
                    ("foo/bar", "foo/bar", language, True),
                    ("foo/bar/baz", "foo/bar", language, True),
                    ("foo/barbaz", "foo/bar", language, False),
                    ("foo/bar-x", "foo/bar", language, False),
                    ("foo/bar.baz", "foo/bar", language, False),
                    ("@scope/pkg/sub", "@scope/pkg", language, True),
                    ("@scope/pkg-extra", "@scope/pkg", language, False),
                ]
            )

    def test_rust_segments(self) -> None:
        for language in ("rust", None):
            self.assert_matches(
                [
                    ("crate::a::b", "crate::a::b", language, True),
                    ("crate::a::b::c", "crate::a::b", language, True),
                    ("crate::a::bar", "crate::a::b", language, False),
                ]
            )

    def test_language_fixes_the_separator(self) -> None:
        self.assert_matches(
            [
                ("requests.adapters", "requests", "python", True),
                ("tokio::sync::mpsc", "tokio", "rust", True),
                ("tokio_util::codec", "tokio", "rust", False),
                ("github.com/org/repo", "github.com", "go", True),
                ("lodash.debounce", "lodash", "js_ts", False),
            ]
        )

    def test_relative_segments_stay_distinct(self) -> None:
        self.assert_matches(
            [
                ("../secret/x", "../secret", "js_ts", True),
                ("secret", "../secret", "js_ts", False),
                ("../secret", "secret", "js_ts", False),
                ("./secret", "secret", "js_ts", False),
            ]
        )

    def test_whitespace_and_trailing_separators_are_ignored(self) -> None:
        self.assert_matches(
            [
                ("pkg.sub.x", " pkg.sub. ", "python", True),
                ("foo/bar/baz", "foo/bar/", "go", True),
                ("crate::a::b", "crate::a::", "rust", True),
            ]
        )

    def test_empty_deny_never_matches(self) -> None:
        self.assert_matches(
            [("pkg", "", "python", False), ("foo/bar", "/", "go", False), ("a", " ", None, False)]
        )


class PythonExtractionTests(unittest.TestCase):
    def test_import_and_alias(self) -> None:
        self.assertEqual(targets_of("m.py", "import a, b.c as d\n"), ["a", "b.c"])

    def test_from_import_emits_module_and_members(self) -> None:
        self.assertEqual(
            targets_of("m.py", "from pkg.sub import helper as h\n"),
            ["pkg.sub", "pkg.sub.helper"],
        )

    def test_star_import_emits_only_the_module(self) -> None:
        self.assertEqual(targets_of("m.py", "from pkg.sub import *\n"), ["pkg.sub"])

    def test_similarly_named_member_does_not_match_deny(self) -> None:
        targets = targets_of("m.py", "from pkg import sub_other\n")
        self.assertFalse(any(matches_deny_prefix(t, "pkg.sub", "python") for t in targets))

    def test_relative_imports_from_regular_module(self) -> None:
        cases = {
            "from .foo import x\n": ["a.b.foo", "a.b.foo.x"],
            "from ..bar import y\n": ["a.bar", "a.bar.y"],
            "from . import z\n": ["a.b", "a.b.z"],
        }
        for content, expected in cases.items():
            with self.subTest(content=content):
                self.assertEqual(targets_of("a/b/c.py", content), expected)

    def test_relative_imports_from_package_init(self) -> None:
        cases = {
            "from .foo import x\n": ["a.b.foo", "a.b.foo.x"],
            "from .. import q\n": ["a", "a.q"],
        }
        for content, expected in cases.items():
            with self.subTest(content=content):
                self.assertEqual(targets_of("a/b/__init__.py", content), expected)

    def test_relative_import_past_repo_root_keeps_a_marker(self) -> None:
        self.assertEqual(
            targets_of("a/c.py", "from ...deep import x\n"), ["...deep", "...deep.x"]
        )

    def test_relative_import_in_src_layout_emits_importable_name(self) -> None:
        targets = targets_of("src/pkg/mod.py", "from .internal import x\n")
        self.assertIn("src.pkg.internal", targets)
        self.assertIn("pkg.internal", targets)

    def test_nested_imports_keep_line_numbers(self) -> None:
        content = "def f():\n    import json\n\nimport os\n"
        self.assertEqual(targets_and_lines("m.py", content), [("json", 2), ("os", 4)])

    def test_strings_and_comments_are_ignored(self) -> None:
        content = '"""\nimport hidden\n"""\n# import commented\nimport os\n'
        self.assertEqual(targets_and_lines("m.py", content), [("os", 5)])

    def test_byte_order_mark_does_not_trigger_fallback(self) -> None:
        specs, warning = extract_imports("m.py", "\ufeffimport os\n")
        self.assertEqual([spec.target for spec in specs], ["os"])
        self.assertIsNone(warning)

    def test_syntax_error_uses_flagged_fallback(self) -> None:
        content = (
            "import a.b  # note\n"
            "from pkg.internal import (\n"
            "    x,\n"
            "    y as z,\n"
            ")\n"
            "# import commented\n"
            "\n"
            "import c; import d\n"
            "def broken(:\n"
        )
        specs, warning = extract_imports("m.py", content)
        self.assertEqual(
            [(spec.target, spec.line) for spec in specs],
            [
                ("a.b", 1),
                ("pkg.internal", 2),
                ("pkg.internal.x", 2),
                ("pkg.internal.y", 2),
                ("c", 8),
                ("d", 8),
            ],
        )
        self.assertTrue(all(spec.fallback for spec in specs))
        self.assertIsNotNone(warning)
        self.assertIn("m.py", warning or "")
        self.assertIn("fallback", warning or "")

    def test_fallback_resolves_relative_imports(self) -> None:
        self.assertEqual(
            targets_of("a/b.py", "from .x import y\nbroken(\n"), ["a.x", "a.x.y"]
        )

    def test_null_byte_uses_fallback(self) -> None:
        specs, warning = extract_imports("m.py", "import a\n\x00\n")
        self.assertEqual([spec.target for spec in specs], ["a"])
        self.assertIsNotNone(warning)


class GoExtractionTests(unittest.TestCase):
    def test_single_and_grouped_imports(self) -> None:
        content = """\
package main

import "fmt"
import alias "example.com/alias"
import _ "example.com/blank"
import . "example.com/dot"
// import "example.com/commented"
/* import "example.com/block" */
import (
	"os" // trailing "example.com/inline"
	log "example.com/log"
	_ "example.com/driver"
	/* "example.com/hidden" */
)
"""
        self.assertEqual(
            targets_and_lines("main.go", content),
            [
                ("fmt", 3),
                ("example.com/alias", 4),
                ("example.com/blank", 5),
                ("example.com/dot", 6),
                ("os", 10),
                ("example.com/log", 11),
                ("example.com/driver", 12),
            ],
        )

    def test_block_comment_preserves_line_numbers(self) -> None:
        content = 'package a\n/*\nimport "hidden"\n*/\nimport "fmt"\n'
        self.assertEqual(targets_and_lines("a.go", content), [("fmt", 5)])

    def test_import_text_inside_strings_is_ignored(self) -> None:
        content = 'package a\n\nvar q = \'"\'\nvar s = `\nimport "raw"\n`\n'
        self.assertEqual(targets_of("a.go", content), [])


class JsTsExtractionTests(unittest.TestCase):
    def test_static_module_forms(self) -> None:
        content = """\
import def from "default-mod";
import { a, b as c } from 'named-mod';
import {
  d,
  e, // trailing
} from "multi-mod";
import * as ns from "ns-mod";
import type { T } from "type-mod";
import "side-effect";
export { f } from "export-named";
export * from "export-star";
export * as g from "export-ns";
const one = require("cjs-double");
const two = require('cjs-single');
const all = { ...require("cjs-spread") };
"""
        self.assertEqual(
            targets_and_lines("a.ts", content),
            [
                ("default-mod", 1),
                ("named-mod", 2),
                ("multi-mod", 3),
                ("ns-mod", 7),
                ("type-mod", 8),
                ("side-effect", 9),
                ("export-named", 10),
                ("export-star", 11),
                ("export-ns", 12),
                ("cjs-double", 13),
                ("cjs-single", 14),
                ("cjs-spread", 15),
            ],
        )

    def test_statements_without_semicolons(self) -> None:
        content = "export default foo\nimport a from 'a'\nimport 'b'\nexport { c } from 'c'\n"
        self.assertEqual(
            targets_and_lines("a.js", content), [("a", 2), ("b", 3), ("c", 4)]
        )

    def test_comments_strings_and_non_imports_are_ignored(self) -> None:
        content = """\
// import x from "line-comment";
/* require("block-comment") */
const text = `
import y from "template";
`;
const quoted = 'require("quoted")';
const lazy = import("dynamic");
obj.require("method");
export const value = 1;
"""
        self.assertEqual(targets_of("a.ts", content), [])

    def test_urls_and_regex_literals_do_not_hide_later_imports(self) -> None:
        content = (
            "const url = \"https://example.com\"; const a = require('after-url');\n"
            "const quotes = /[\"'`]/g;\n"
            "const b = require('after-regex');\n"
        )
        self.assertEqual(targets_and_lines("a.js", content), [("after-url", 1), ("after-regex", 3)])

    def test_malformed_quotes_do_not_crash(self) -> None:
        self.assertEqual(targets_of("a.js", "import \"5'abc'\n"), [])


class RustExtractionTests(unittest.TestCase):
    def test_use_forms(self) -> None:
        content = """\
use std::collections::HashMap;
pub use crate::api::Client;
pub(crate) use crate::db::Pool as DbPool;
use crate::foo::{bar, baz::{self, Qux}, self};
use crate::multi::{
    // use crate::hidden;
    one,
    two as renamed, /* three, */
};
extern crate serde;
use crate::glob::*;
use ::rooted::path;
"""
        self.assertEqual(
            targets_and_lines("lib.rs", content),
            [
                ("std::collections::HashMap", 1),
                ("crate::api::Client", 2),
                ("crate::db::Pool", 3),
                ("crate::foo::bar", 4),
                ("crate::foo::baz", 4),
                ("crate::foo::baz::Qux", 4),
                ("crate::foo", 4),
                ("crate::multi::one", 5),
                ("crate::multi::two", 5),
                ("serde", 10),
                ("crate::glob", 11),
                ("rooted::path", 12),
            ],
        )

    def test_comments_and_strings_are_ignored(self) -> None:
        content = """\
// use crate::commented;
/* extern crate ghost; */
const TEXT: &str = "
use crate::string;
";
const RAW: &str = r#"
use crate::raw_string;
"#;
const QUOTE: char = '"';
fn borrow<'a>(x: &'a str) -> &'a str { x }
use crate::real;
"""
        self.assertEqual(targets_and_lines("lib.rs", content), [("crate::real", 11)])


class UnknownLanguageTests(unittest.TestCase):
    def test_unknown_language_has_no_imports(self) -> None:
        self.assertEqual(extract_imports("notes.txt", "import os\n"), ([], None))


class ValidateRulesTests(unittest.TestCase):
    def assert_single_error(self, rule: BoundaryRule, fragment: str) -> None:
        errors = validate_rule(rule)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn(fragment, errors[0])

    def test_valid_rules(self) -> None:
        for level in (None, "block", "warn"):
            with self.subTest(level=level):
                self.assertEqual(validate_rule(make_rule(level=level)), [])

    def test_blank_required_strings(self) -> None:
        for blank in ("", "  \t"):
            with self.subTest(blank=blank):
                self.assert_single_error(make_rule(reason=blank), "reason is required")
                self.assert_single_error(make_rule(rule_id=blank), "rule_id is required")

    def test_empty_collections(self) -> None:
        self.assert_single_error(make_rule(from_globs=()), "from_globs must contain")
        self.assert_single_error(make_rule(deny=()), "deny must contain")

    def test_empty_entries(self) -> None:
        self.assert_single_error(make_rule(from_globs=("src/**", " ")), "from_globs must not")
        self.assert_single_error(make_rule(deny=("",)), "deny must not")
        self.assert_single_error(make_rule(exclude=("",)), "exclude must not")

    def test_invalid_level(self) -> None:
        self.assert_single_error(make_rule(level="error"), "level must be")

    def test_duplicate_rule_id_is_reported_once(self) -> None:
        errors = validate_rules([make_rule(), make_rule(), make_rule(), make_rule(rule_id="b")])
        self.assertEqual(errors, ["duplicate rule_id 'guard'"])


class EvaluateDeltaTests(unittest.TestCase):
    def test_historical_violation_is_not_reported(self) -> None:
        report = evaluate_change(
            [make_rule()],
            {"src/app.py": "import pkg.internal\n"},
            {"src/app.py": "import os\nimport pkg.internal\n"},
        )
        self.assertEqual(report.violations, [])
        self.assertEqual(report.findings, [])

    def test_new_violation_is_reported_once_per_statement(self) -> None:
        report = evaluate_change(
            [make_rule()],
            {"src/app.py": "import os\n"},
            {"src/app.py": "import os\nfrom pkg.internal import db, cache\n"},
        )
        self.assertEqual([(v.imported, v.line) for v in report.violations], [("pkg.internal", 2)])
        self.assertEqual(codes_of(report), ["CHK-IMPORT-BOUNDARY"])
        self.assertEqual((report.findings[0].file, report.findings[0].line), ("src/app.py", 2))

    def test_new_file_has_an_empty_baseline(self) -> None:
        report = evaluate_change([make_rule()], {}, {"src/new.py": "import pkg.internal.db\n"})
        self.assertEqual([v.imported for v in report.violations], ["pkg.internal.db"])

    def test_deleted_file_is_skipped(self) -> None:
        report = evaluate_change(
            [make_rule()],
            {"src/app.py": "import pkg.internal\n"},
            {},
            [make_stat("src/app.py")],
        )
        self.assertEqual(report.findings, [])

    def test_repeats_are_deduplicated_per_line(self) -> None:
        content = "import pkg.internal; import pkg.internal\nimport pkg.internal\n"
        report = evaluate_change([make_rule()], {}, {"src/app.py": content})
        self.assertEqual([v.line for v in report.violations], [1, 2])

    def test_first_matching_deny_is_recorded(self) -> None:
        rule = make_rule(deny=("other", "pkg", "pkg.internal"))
        report = evaluate_change([rule], {}, {"src/app.py": "import pkg.internal\n"})
        self.assertEqual([v.matched_deny for v in report.violations], ["pkg"])

    def test_each_matching_rule_reports(self) -> None:
        rules = [make_rule(), make_rule(rule_id="second", level="warn")]
        report = evaluate_change(rules, {}, {"src/app.py": "import pkg.internal\n"})
        self.assertEqual(
            [(v.rule_id, v.severity) for v in report.violations],
            [("guard", "error"), ("second", "warning")],
        )

    def test_relative_import_in_src_layout_is_caught(self) -> None:
        report = evaluate_change(
            [make_rule()], {}, {"src/pkg/api.py": "from .internal import db\n"}
        )
        self.assertEqual([v.imported for v in report.violations], ["pkg.internal"])


class EvaluateRenameTests(unittest.TestCase):
    def test_existing_import_is_compared_against_old_path(self) -> None:
        base = {"src/old.py": "import pkg.internal\n"}
        head = {"src/new.py": "import pkg.internal\n"}

        renamed = evaluate_change([make_rule()], base, head, [make_stat("src/new.py", "src/old.py")])
        self.assertEqual(renamed.violations, [])

        # Control: without old_path the same content counts as a new file.
        added = evaluate_change([make_rule()], base, head, [make_stat("src/new.py")])
        self.assertEqual(len(added.violations), 1)

    def test_import_added_during_rename_is_reported(self) -> None:
        report = evaluate_change(
            [make_rule(deny=("pkg.internal", "pkg.secret"))],
            {"src/old.py": "import pkg.internal\n"},
            {"src/new.py": "import pkg.internal\nimport pkg.secret\n"},
            [make_stat("src/new.py", "src/old.py")],
        )
        self.assertEqual(
            [(v.file, v.imported) for v in report.violations], [("src/new.py", "pkg.secret")]
        )


class EvaluateScopeTests(unittest.TestCase):
    def test_exclude_and_from_globs_limit_the_scan(self) -> None:
        source = "import pkg.internal\n"
        report = evaluate_change(
            [make_rule(exclude=("**/*_test.py",))],
            {},
            {"src/app.py": source, "src/a/app_test.py": source, "tools/run.py": source},
        )
        self.assertEqual([v.file for v in report.violations], ["src/app.py"])

    def test_binary_and_unknown_files_are_not_read(self) -> None:
        stats = [make_stat("src/app.py", is_binary=True), make_stat("src/notes.txt")]
        with mock.patch.object(import_boundary, "read_file_at_ref") as read:
            report = evaluate_import_boundaries("unused", "base", "head", [make_rule()], stats)
        read.assert_not_called()
        self.assertEqual(report.findings, [])

    def test_empty_rules_skip_the_scan_but_keep_other_signals(self) -> None:
        stats = [make_stat("src/app.py"), make_stat(".golangci.yml")]
        with mock.patch.object(
            import_boundary,
            "read_file_at_ref",
            side_effect=lambda _r, _ref, p: "depguard: {}\n" if p == ".golangci.yml" else None,
        ) as read:
            report = evaluate_import_boundaries(
                "unused", "base", "head", [], stats, base_rules=[make_rule()], head_rules=[]
            )
        self.assertFalse(any(call.args[2] == "src/app.py" for call in read.call_args_list))
        self.assertEqual(report.violations, [])
        self.assertEqual(
            codes_of(report),
            ["CHK-IMPORT-BOUNDARY-RELAXED", "CHK-IMPORT-BOUNDARY-NATIVE"],
        )


class EvaluateSeverityTests(unittest.TestCase):
    FILES = {
        "src/a.py": "import forbidden.x\n",
        "src/a.go": 'package a\n\nimport "forbidden/x"\n',
        "src/a.ts": 'import x from "forbidden/x";\n',
        "src/a.rs": "use forbidden::x;\n",
    }

    def severities(self, level: str | None) -> dict[str, str]:
        rule = make_rule(deny=("forbidden",), level=level)
        report = evaluate_change([rule], {}, self.FILES)
        return {violation.language: violation.severity for violation in report.violations}

    def test_default_blocks_python_and_warns_elsewhere(self) -> None:
        self.assertEqual(
            self.severities(None),
            {"python": "error", "go": "warning", "js_ts": "warning", "rust": "warning"},
        )

    def test_explicit_level_overrides_the_default(self) -> None:
        languages = ("python", "go", "js_ts", "rust")
        self.assertEqual(self.severities("block"), dict.fromkeys(languages, "error"))
        self.assertEqual(self.severities("warn"), dict.fromkeys(languages, "warning"))

    def test_finding_severity_follows_violation_severity(self) -> None:
        for level, emit in (("block", err), ("warn", warn)):
            with self.subTest(level=level):
                report = evaluate_change(
                    [make_rule(level=level)], {}, {"src/app.py": "import pkg.internal\n"}
                )
                self.assertEqual(
                    [finding.severity for finding in report.findings], [severity_from(emit)]
                )

    def test_ast_fallback_downgrades_unset_level_and_preserves_explicit_block(self) -> None:
        report_unset = evaluate_change(
            [make_rule(level=None)],
            {},
            {"src/app.py": "import pkg.internal\ndef broken(:\n"},
        )
        self.assertEqual(
            [(v.severity, v.degraded_from_ast) for v in report_unset.violations],
            [("warning", True)],
        )
        self.assertEqual(len(report_unset.warnings), 1)
        self.assertEqual(
            codes_of(report_unset), ["CHK-IMPORT-BOUNDARY-DEGRADED", "CHK-IMPORT-BOUNDARY"]
        )
        self.assertEqual(report_unset.findings[0].file, "src/app.py")

        report_block = evaluate_change(
            [make_rule(level="block")],
            {},
            {"src/app.py": "import pkg.internal\ndef broken(:\n"},
        )
        self.assertEqual(
            [(v.severity, v.degraded_from_ast) for v in report_block.violations],
            [("error", True)],
        )


class EvaluateReportTests(unittest.TestCase):
    def test_config_errors_are_reported_once_and_rule_is_not_scanned(self) -> None:
        invalid = make_rule(reason=" ")
        with mock.patch.object(import_boundary, "read_file_at_ref") as read:
            report = evaluate_import_boundaries(
                "unused", "base", "head", [invalid], [make_stat("src/a.py")], head_rules=[invalid]
            )
        read.assert_not_called()
        self.assertEqual(len(report.config_errors), 1)
        self.assertEqual(codes_of(report), ["CHK-IMPORT-BOUNDARY-CONFIG"])
        self.assertEqual(report.findings[0].severity, severity_from(err))

    def test_invalid_head_rules_are_reported(self) -> None:
        report = evaluate_import_boundaries(
            "unused", "base", "head", [], [], head_rules=[make_rule(level="fatal")]
        )
        self.assertEqual(codes_of(report), ["CHK-IMPORT-BOUNDARY-CONFIG"])

    def test_relaxations_need_both_rule_sets(self) -> None:
        only_base = evaluate_import_boundaries(
            "unused", "base", "head", [], [], base_rules=[make_rule()]
        )
        self.assertEqual(only_base.relaxations, [])

        both = evaluate_import_boundaries(
            "unused", "base", "head", [], [], base_rules=[make_rule()], head_rules=[]
        )
        self.assertEqual([r.kind for r in both.relaxations], ["rule_deleted"])
        self.assertEqual(codes_of(both), ["CHK-IMPORT-BOUNDARY-RELAXED"])
        self.assertEqual(both.findings[0].severity, severity_from(warn))

    def test_json_shape(self) -> None:
        report = evaluate_change(
            [make_rule()],
            {"src/app.py": "import os\n"},
            {"src/app.py": "import os\nimport pkg.internal\n"},
        )
        payload = report.to_dict()
        self.assertEqual(json.loads(json.dumps(payload)), payload)
        self.assertEqual(
            set(payload),
            {
                "rules_evaluated",
                "files_scanned",
                "violations",
                "relaxations",
                "degraded",
                "native_gates_changed",
            },
        )
        self.assertEqual(payload["rules_evaluated"], ["guard"])
        self.assertEqual(payload["files_scanned"], 1)
        self.assertEqual(
            payload["violations"],
            [
                {
                    "rule_id": "guard",
                    "path": "src/app.py",
                    "line": 2,
                    "language": "python",
                    "import": "pkg.internal",
                    "matched_deny": "pkg.internal",
                    "severity": "error",
                    "extraction": "ast",
                    "reason": "keep layers acyclic",
                }
            ],
        )

    def test_rule_to_dict_is_json_stable(self) -> None:
        payload = make_rule(exclude=("src/gen/**",)).to_dict()
        self.assertEqual(json.loads(json.dumps(payload)), payload)


class RuleRelaxationTests(unittest.TestCase):
    def kinds(self, base: BoundaryRule, head: BoundaryRule) -> list[str]:
        relaxations = detect_rule_relaxations({base.rule_id: base}, {head.rule_id: head})
        return [relaxation.kind for relaxation in relaxations]

    def test_rule_deleted(self) -> None:
        relaxations = detect_rule_relaxations({"guard": make_rule()}, {})
        self.assertEqual([(r.rule_id, r.kind) for r in relaxations], [("guard", "rule_deleted")])

    def test_deny_narrowed_names_the_lost_entry(self) -> None:
        base = make_rule(deny=("a", "b"))
        relaxations = detect_rule_relaxations({"guard": base}, {"guard": make_rule(deny=("a",))})
        self.assertEqual([r.kind for r in relaxations], ["deny_narrowed"])
        self.assertIn("b", relaxations[0].detail)

    def test_exclude_widened(self) -> None:
        self.assertEqual(
            self.kinds(make_rule(), make_rule(exclude=("src/x/**",))), ["exclude_widened"]
        )

    def test_from_narrowed(self) -> None:
        base = make_rule(from_globs=("src/**", "lib/**"))
        self.assertEqual(self.kinds(base, make_rule()), ["from_narrowed"])

    def test_level_downgraded(self) -> None:
        for before, after in (("block", "warn"), ("block", None), (None, "warn")):
            with self.subTest(before=before, after=after):
                self.assertEqual(
                    self.kinds(make_rule(level=before), make_rule(level=after)),
                    ["level_downgraded"],
                )

    def test_multiple_relaxations_on_one_rule(self) -> None:
        base = make_rule(deny=("a", "b"), level="block")
        head = make_rule(deny=("a",), exclude=("src/x/**",), level="warn")
        self.assertEqual(
            self.kinds(base, head), ["deny_narrowed", "exclude_widened", "level_downgraded"]
        )

    def test_new_guard_rule_is_not_a_relaxation(self) -> None:
        """D1-POS-002: a dependency is removed and a rule now guards against it."""
        guard = make_rule(rule_id="no-testify", deny=("github.com/stretchr/testify",))
        existing = make_rule()
        self.assertEqual(detect_rule_relaxations({}, {"no-testify": guard}), [])
        self.assertEqual(
            detect_rule_relaxations({"guard": existing}, {"guard": existing, "no-testify": guard}),
            [],
        )

    def test_tightening_and_no_change_are_not_relaxations(self) -> None:
        cases = {
            "unchanged": (make_rule(), make_rule()),
            "reordered": (make_rule(deny=("a", "b")), make_rule(deny=("b", "a"))),
            "deny added": (make_rule(deny=("a",)), make_rule(deny=("a", "b"))),
            "exclude removed": (make_rule(exclude=("src/x/**",)), make_rule()),
            "from added": (make_rule(), make_rule(from_globs=("src/**", "lib/**"))),
            "warn to block": (make_rule(level="warn"), make_rule(level="block")),
            "default to block": (make_rule(level=None), make_rule(level="block")),
            "warn to default": (make_rule(level="warn"), make_rule(level=None)),
        }
        for name, (base, head) in cases.items():
            with self.subTest(name=name):
                self.assertEqual(self.kinds(base, head), [])


class NativeGateTests(unittest.TestCase):
    GATES = {
        ".golangci.yml": "golangci_depguard",
        "components/DEPS.list": "deps_list",
        "staging/import-restrictions.yaml": "k8s_import_restrictions",
        "build/lib/layersChecker.ts": "ts_layers_checker",
        "src/go/build/deps_test.go": "go_deps_test",
        "eslint.config.mjs": "eslint_restricted_imports",
        "web/.eslintrc.json": "eslint_restricted_imports",
    }

    def test_known_gate_files_are_detected(self) -> None:
        changes = detect_native_gate_changes([*self.GATES, "src/app.py", "my_deps_test.go"])
        self.assertEqual({change.path: change.kind for change in changes}, self.GATES)

    def test_old_paths_are_checked_and_deduplicated(self) -> None:
        changes = detect_native_gate_changes(
            [".golangci.yml", "./.golangci.yml", "lint/disabled.yml"],
            old_paths=[".golangci.yml", "lint/.golangci.yaml"],
        )
        self.assertEqual(
            [change.path for change in changes], [".golangci.yml", "lint/.golangci.yaml"]
        )

    def test_evaluation_emits_one_notice_per_gate(self) -> None:
        stats = [make_stat(path) for path in self.GATES]
        stats.append(make_stat("docs/old-gate.txt", ".golangci.yml"))

        def fake_read(_repo: str, _ref: str, path: str) -> str:
            if ".golangci" in path:
                return "linters:\n  enable:\n    - depguard\n"
            if "eslint" in path:
                return '{"rules": {"no-restricted-imports": "error"}}\n'
            return ""

        with mock.patch.object(import_boundary, "read_file_at_ref", side_effect=fake_read):
            report = evaluate_import_boundaries("unused", "base", "head", [], stats)
        self.assertEqual(
            codes_of(report), ["CHK-IMPORT-BOUNDARY-NATIVE"] * len(self.GATES)
        )
        self.assertEqual([finding.file for finding in report.findings], list(self.GATES))
        self.assertEqual(
            {finding.severity for finding in report.findings}, {severity_from(notice)}
        )


class ParseRulesMappingTests(unittest.TestCase):
    VALID = {"from": ["src/**"], "deny": ["pkg.internal"], "reason": "keep layers acyclic"}

    def assert_rejected(self, body: Any, *fragments: str) -> None:
        rules, errors = parse_rules_mapping({"guard": body})
        self.assertEqual(rules, [])
        self.assertEqual(len(errors), len(fragments), errors)
        for fragment, error in zip(fragments, errors):
            self.assertIn("'guard'", error)
            self.assertIn(fragment, error)

    def test_valid_rules(self) -> None:
        rules, errors = parse_rules_mapping(
            {
                "guard": self.VALID,
                "full": {**self.VALID, "exclude": ["src/gen/**"], "level": "warn"},
                "nulls": {**self.VALID, "exclude": None, "level": None},
            }
        )
        self.assertEqual(errors, [])
        self.assertEqual(
            rules,
            [
                make_rule(),
                make_rule(rule_id="full", exclude=("src/gen/**",), level="warn"),
                make_rule(rule_id="nulls"),
            ],
        )

    def test_from_globs_alias(self) -> None:
        body = {"from_globs": ["src/**"], "deny": ["pkg.internal"], "reason": "keep layers acyclic"}
        self.assertEqual(parse_rules_mapping({"guard": body}), ([make_rule()], []))
        self.assert_rejected({**body, "from": ["src/**"]}, "not both")

    def test_missing_fields(self) -> None:
        self.assert_rejected({"from": ["src/**"], "deny": ["x"]}, "reason is required")
        self.assert_rejected({"reason": "why"}, "from_globs must contain", "deny must contain")

    def test_bad_types(self) -> None:
        self.assert_rejected(["not", "a", "mapping"], "must be a mapping")
        self.assert_rejected({**self.VALID, "from": "src/**"}, "from must be a list of strings")
        self.assert_rejected({**self.VALID, "deny": ["ok", 3]}, "deny must be a list of strings")
        self.assert_rejected(
            {**self.VALID, "reason": 7, "level": True},
            "reason must be a string",
            "level must be a string",
        )

    def test_invalid_level(self) -> None:
        self.assert_rejected({**self.VALID, "level": "fatal"}, "level must be")

    def test_unknown_keys(self) -> None:
        self.assert_rejected({**self.VALID, "exlude": ["src/x/**"]}, "unknown key 'exlude'")

    def test_non_mapping_and_non_string_id(self) -> None:
        not_a_mapping: Any = ["guard"]
        self.assertEqual(len(parse_rules_mapping(not_a_mapping)[1]), 1)
        numeric_id: Any = {1: self.VALID}
        rules, errors = parse_rules_mapping(numeric_id)
        self.assertEqual(rules, [])
        self.assertIn("rule_id must be a string", errors[0])

    def test_valid_rules_survive_an_invalid_sibling(self) -> None:
        rules, errors = parse_rules_mapping({"guard": self.VALID, "bad": {}})
        self.assertEqual(rules, [make_rule()])
        self.assertTrue(errors)
        self.assertTrue(all("'bad'" in error for error in errors))


class StandaloneContractTests(unittest.TestCase):
    ALLOWED_INTERNAL = {
        "no_slop_pr.models",
        "no_slop_pr.git_ops",
        "no_slop_pr.checks.diff",
    }

    def test_only_allowed_top_level_imports(self) -> None:
        source = Path(import_boundary.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        top_level = {id(node) for node in tree.body}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, f"relative import on line {node.lineno}")
                modules = [node.module or ""]
            else:
                continue
            self.assertIn(id(node), top_level, f"nested import on line {node.lineno}")
            for module in modules:
                with self.subTest(module=module):
                    root = module.partition(".")[0]
                    if root == "no_slop_pr":
                        self.assertIn(module, self.ALLOWED_INTERNAL)
                    else:
                        self.assertIn(root, sys.stdlib_module_names)


if __name__ == "__main__":
    unittest.main()
