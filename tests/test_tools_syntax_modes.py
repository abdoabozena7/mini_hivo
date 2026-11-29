"""Offline tests for lexical CSS checks and syntax-only Node parser modes."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from hivo.tools import ToolContext, create_tool_binding, execute_tool
from hivo.tools.syntax import check_syntax


class TestSyntaxModes(unittest.TestCase):
    def test_write_tool_reports_broken_css_at_the_mutation_boundary(self) -> None:
        with TemporaryDirectory() as name:
            root = Path(name)
            ctx = ToolContext(workspace_root=root)
            content = ".panel {\n  display: block;\n"
            result = execute_tool("write_file", {"path": "layout.css", "content": content}, ctx)
            self.assertTrue(result["ok"])
            self.assertFalse(result["data"]["syntax_ok"])
            self.assertIn("missing '}'", result["data"]["syntax_error"])
            self.assertEqual((root / "layout.css").read_bytes(), content.encode("utf-8"))

    def test_css_ignores_braces_in_comments_strings_escapes_and_urls(self) -> None:
        css = (
            "/* comment with extra } */\r\n"
            "@media screen {\r\n"
            r""".tag\} { content: "\"}}" '{'; background: url(data:text/plain,}); }""" "\r\n"
            "}\r\n"
        )
        self.assertIsNone(check_syntax("styles.CSS", css))
        self.assertIn("line 5: unexpected '}'", check_syntax("styles.css", css + "}\r\n") or "")
        self.assertIn("line 2: missing '}'", check_syntax("styles.css", css[:-3]) or "")

    def test_css_unterminated_comment_and_string_are_not_a_pass(self) -> None:
        for css, error in (
            ("a {\n/* comment ending at EOF }", "line 2: unterminated comment"),
            ('a {\ncontent: "unclosed }', "line 2: unterminated string"),
        ):
            with self.subTest(css=css):
                self.assertIn(error, check_syntax("styles.css", css) or "")

    def test_python_and_json_diagnostics_keep_their_formats(self) -> None:
        self.assertIsNone(check_syntax("a.py", "raise RuntimeError('not executed')"))
        self.assertIn("Python SyntaxError at line 2:", check_syntax("a.py", "x = 0\nx = (") or "")
        self.assertIsNone(check_syntax("a.json", '{"x": [1, null]}'))
        self.assertIn("JSONDecodeError at line 2, col 2:", check_syntax("a.json", "{\n bad}") or "")

    def test_worker_write_reports_missing_node_as_unavailable(self) -> None:
        paths = ["app.js", "app.mjs", "app.cjs"]
        content = "const answer = 42;\n"
        with TemporaryDirectory(dir=Path(__file__).resolve().parents[1], prefix=".syntax-test-") as name:
            root = Path(name)
            binding = create_tool_binding("orchestrator", context=ToolContext(workspace_root=root))
            worker = binding.spawn_worker_binding({"target_files": paths})
            with patch("hivo.tools.syntax.shutil.which", return_value=None):
                for path in paths:
                    with self.subTest(path=path):
                        result, observation = worker.execute_call("write_file", {"path": path, "content": content})
                        self.assertTrue(result["ok"], result)
                        self.assertEqual((root / path).read_bytes(), content.encode("utf-8"))
                        self.assertIs(result["data"]["syntax_ok"], False, result)
                        diagnostic = result["data"]["syntax_error"] or ""
                        self.assertIn("unavailable: Node.js executable not found on PATH", diagnostic)
                        self.assertIn(diagnostic, observation)

    def test_node_process_failure_does_not_report_success(self) -> None:
        with patch("hivo.tools.syntax.shutil.which", return_value="node"):
            for failure, message in (
                (OSError(), "could not start"),
                (subprocess.TimeoutExpired("node", 5), "timed out"),
            ):
                with (
                    self.subTest(failure=failure),
                    patch("hivo.tools.syntax.subprocess.run", side_effect=failure),
                ):
                    self.assertIn(message, check_syntax("app.mjs", "export const x = ;") or "")


@unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
class TestNodeSyntaxModes(unittest.TestCase):
    def test_explicit_module_and_commonjs_extensions_select_distinct_grammars(self) -> None:
        with_stmt = "with ({}) {}"
        self.assertIn("SyntaxError", check_syntax("app.mjs", with_stmt) or "")
        self.assertIsNone(check_syntax("app.cjs", with_stmt))
        self.assertIn("SyntaxError", check_syntax("app.cjs", "export const x = 1;") or "")

    def test_worker_module_parse_does_not_execute_or_resolve_imports(self) -> None:
        with (
            TemporaryDirectory(dir=Path(__file__).resolve().parents[1], prefix=".syntax-test-") as name,
            patch.dict(os.environ, {"NODE_OPTIONS": "--require=./missing-syntax-test-preload.cjs"}),
        ):
            root = Path(name)
            binding = create_tool_binding("orchestrator", context=ToolContext(workspace_root=root))
            worker = binding.spawn_worker_binding({"target_files": ["app.mjs"]})
            source = 'import "./not-a-syntax-test-dependency.mjs";\nthrow new Error("do not run");'
            valid, _ = worker.execute_call("write_file", {"path": "app.mjs", "content": source})
            self.assertTrue(valid["ok"], valid)
            self.assertIs(valid["data"]["syntax_ok"], True, valid)
            self.assertIsNone(valid["data"]["syntax_error"])
            self.assertEqual((root / "app.mjs").read_bytes(), source.encode("utf-8"))

            invalid, _ = worker.execute_call(
                "write_file", {"path": "app.mjs", "content": "export const x = ;", "overwrite": True},
            )
            self.assertTrue(invalid["ok"], invalid)
            self.assertIs(invalid["data"]["syntax_ok"], False, invalid)
            diagnostic = invalid["data"]["syntax_error"] or ""
            self.assertTrue(diagnostic.startswith("JavaScript syntax check failed:"), diagnostic)
            self.assertIn("SyntaxError", diagnostic)

    def test_bounded_project_package_mode_for_js_with_nested_override(self) -> None:
        with TemporaryDirectory(dir=Path(__file__).resolve().parents[1], prefix=".syntax-test-") as tmp:
            outside = Path(tmp)
            (outside / "package.json").write_text('{"type":"module"}', encoding="utf-8")
            workspace = outside / "workspace"
            nested = workspace / "nested"
            nested.mkdir(parents=True)
            source = "export const x = 1;"
            self.assertIn("SyntaxError", check_syntax("app.js", source, workspace_root=workspace) or "")

            (workspace / "package.json").write_text('{"type":"module"}', encoding="utf-8")
            self.assertIsNone(check_syntax("new/app.js", source, workspace_root=workspace))
            self.assertIn("SyntaxError", check_syntax("new/app.cjs", source, workspace_root=workspace) or "")

            (nested / "package.json").write_text('{"type":"commonjs"}', encoding="utf-8")
            self.assertIn(
                "SyntaxError",
                check_syntax("nested/app.js", source, workspace_root=workspace) or "",
            )
            self.assertIsNone(check_syntax("nested/app.mjs", source, workspace_root=workspace))
