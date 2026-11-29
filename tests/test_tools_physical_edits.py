"""Functional tests for physical Hashline anchors and byte-preserving edits."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from hivo.tools import ERR_EDIT_APPLY, ERR_INVALID_TARGET, ToolContext, execute_tool, line_hash


class TestToolsPhysicalEdits(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=".")))
        self.path = root / "example.py"
        self.ctx = ToolContext(workspace_root=root, allowed_paths=(self.path.name,))

    def call(self, tool: str, **args):
        return execute_tool(tool, {"path": self.path.name, **args}, self.ctx)

    def assert_window(self, result, *lines: str) -> list[str]:
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["data"]["syntax_ok"], result)
        expected = [f"{i}:{line_hash(line)}| {line}" for i, line in enumerate(lines, start=1)]
        reread = self.call("read_file")
        self.assertTrue(reread["ok"], reread)
        self.assertEqual(reread["data"]["total_lines"], len(lines))
        self.assertEqual(reread["data"]["content"], "\n".join(expected))
        count = result["data"].get("total_lines", result["data"].get("line_count"))
        self.assertEqual(count, len(lines))
        self.assertEqual(result["data"]["updated_window"], reread["data"]["content"])
        return result["data"]["updated_window"].split("\n")

    def test_hashline_replacement_preserves_untouched_mixed_endings(self) -> None:
        prefix = "# café\n".encode("utf-8")
        suffix = b"# keep CRLF\r\n# keep LF\n"
        original = prefix + b"value = 1\r\n" + suffix
        self.path.write_bytes(original)

        rejected = self.call(
            "edit_file", operation="replace", start_anchor="5:00", content="value = 2"
        )
        self.assertEqual(rejected["error_code"], ERR_EDIT_APPLY)
        self.assertEqual(self.path.read_bytes(), original)

        read = self.call("read_file")
        anchor = read["data"]["content"].split("\n")[1]
        result = self.call("edit_file", operation="replace", start_anchor=anchor, content="value = 2")
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.path.read_bytes(), prefix + b"value = 2\r\n" + suffix)
        self.assert_window(result, "# café", "value = 2", "# keep CRLF", "# keep LF")

    def test_hashline_unicode_separator_is_content_and_refreshed_anchor_is_usable(self) -> None:
        line = 'message = "café\u2028雪"'
        untouched = (line + "\n").encode("utf-8")
        suffix = b"# tail\n"
        self.path.write_bytes(b"value = 1\n" + untouched + suffix)

        result = self.call(
            "edit_file", operation="replace", start_anchor=f"1:{line_hash('value = 1')}", content="value = 2"
        )
        self.assertTrue(result["ok"], result)
        expected = b"value = 2\n" + untouched + suffix
        self.assertEqual(self.path.read_bytes(), expected)
        anchors = self.assert_window(result, "value = 2", line, "# tail")

        rejected = self.call(
            "edit_file", operation="delete", start_anchor=f"4:{line_hash('# tail')}"
        )
        self.assertEqual(rejected["error_code"], ERR_EDIT_APPLY)
        self.assertEqual(self.path.read_bytes(), expected)

        replacement = 'message = "thé\u2028雪"'
        result = self.call("edit_file", operation="replace", start_anchor=anchors[1], content=replacement)
        self.assertEqual(self.path.read_bytes(), b"value = 2\n" + (replacement + "\n").encode("utf-8") + suffix)
        self.assert_window(result, "value = 2", replacement, "# tail")

    def test_invalid_utf8_is_rejected_without_writing(self) -> None:
        original = b"value = 1\n# \xff\n"
        self.path.write_bytes(original)
        for tool, args in (
            ("edit_file", {"operation": "delete", "start_anchor": f"1:{line_hash('value = 1')}"}),
            ("edit_line_range", {"start_line": 1, "end_line": 1, "delete_lines": True}),
        ):
            with self.subTest(tool=tool):
                result = self.call(tool, **args)
                self.assertEqual(result["error_code"], ERR_INVALID_TARGET)
                self.assertEqual(self.path.read_bytes(), original)

    def test_line_range_replaces_only_the_requested_physical_lines(self) -> None:
        line = 'label = "é\u2028雪"'
        prefix = (line + "\r\n").encode("utf-8")
        suffix = b"# unmodified\n# tail\r\n"
        original = prefix + b"old = 1\r\nold = 2\n" + suffix
        self.path.write_bytes(original)

        rejected = self.call("edit_line_range", start_line=3, end_line=2, new_content="value = 3")
        self.assertEqual(rejected["error_code"], ERR_EDIT_APPLY)
        self.assertEqual(self.path.read_bytes(), original)

        result = self.call("edit_line_range", start_line=2, end_line=3, new_content="value = 3")
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.path.read_bytes(), prefix + b"value = 3\n" + suffix)
        self.assert_window(result, line, "value = 3", "# unmodified", "# tail")

    def test_unified_diff_does_not_rewrite_context_lines(self) -> None:
        line = 'label = "é\u2028雪"'
        prefix = (line + "\n").encode("utf-8")
        context = b"# unmodified LF\n"
        suffix = b"# tail\r\n"
        original = prefix + b"old = 1\r\n" + context + b"old = 2\r\n" + suffix
        self.path.write_bytes(original)
        diff = "@@ -2,3 +2,3 @@\n-old = 1\n+new = 1\n # unmodified LF\n-old = 2\n+new = 2\n"

        rejected = self.call("edit_unified_diff", diff=diff + "@@ -5 +5 @@\n-# missing\n+# changed\n")
        self.assertEqual(rejected["error_code"], ERR_EDIT_APPLY)
        self.assertEqual(self.path.read_bytes(), original)

        result = self.call("edit_unified_diff", diff=diff)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.path.read_bytes(), prefix + b"new = 1\r\n" + context + b"new = 2\r\n" + suffix)
        self.assert_window(result, line, "new = 1", "# unmodified LF", "new = 2", "# tail")

    def test_write_and_exact_replacement_return_physical_windows(self) -> None:
        line = 'label = "é\u2028雪"'
        original = line + "\r\nvalue = 1\n"
        result = self.call("write_file", content=original)
        self.assertEqual(self.path.read_bytes(), original.encode("utf-8"))
        self.assert_window(result, line, "value = 1")

        rejected = self.call("edit_search_replace", old_string="missing", new_string="value = 3")
        self.assertEqual(rejected["error_code"], ERR_EDIT_APPLY)
        self.assertEqual(self.path.read_bytes(), original.encode("utf-8"))

        result = self.call("edit_search_replace", old_string="value = 1", new_string="value = 2")
        self.assertEqual(self.path.read_bytes(), (line + "\r\nvalue = 2\n").encode("utf-8"))
        self.assert_window(result, line, "value = 2")

    def test_empty_and_unterminated_files_retain_edit_compatibility(self) -> None:
        self.path.write_bytes(b"")
        rejected = self.call("edit_line_range", start_line=1, end_line=1, new_content="value = 1")
        self.assertEqual(rejected["error_code"], ERR_EDIT_APPLY)
        self.assertEqual(self.path.read_bytes(), b"")

        result = self.call("edit_line_range", start_line=0, end_line=0, new_content="value = 1")
        self.assertEqual(self.path.read_bytes(), b"value = 1\n")
        self.assert_window(result, "value = 1")

        self.path.write_bytes(b"value = 1\r\nvalue = 2")
        result = self.call("edit_line_range", start_line=2, end_line=2, new_content="value = 3\n")
        self.assertEqual(self.path.read_bytes(), b"value = 1\r\nvalue = 3")
        anchors = self.assert_window(result, "value = 1", "value = 3")

        result = self.call("edit_file", operation="insert_after", start_anchor=anchors[1], content="value = 4")
        self.assertEqual(self.path.read_bytes(), b"value = 1\r\nvalue = 3\r\nvalue = 4")
        anchors = self.assert_window(result, "value = 1", "value = 3", "value = 4")

        result = self.call("edit_file", operation="delete", start_anchor=anchors[2])
        self.assertEqual(self.path.read_bytes(), b"value = 1\r\nvalue = 3\r\n")
        self.assert_window(result, "value = 1", "value = 3")

        diff = "@@ -2 +2 @@\n-value = 3\n+value = 4\n\\ No newline at end of file\n"
        result = self.call("edit_unified_diff", diff=diff)
        self.assertEqual(self.path.read_bytes(), b"value = 1\r\nvalue = 4")
        self.assert_window(result, "value = 1", "value = 4")
