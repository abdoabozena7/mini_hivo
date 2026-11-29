"""Offline tests for qualified references through the code_intel tool."""

from __future__ import annotations

from hashlib import blake2b
from pathlib import Path
import tempfile
from typing import Any
import unittest

from hivo.tools import ToolContext, execute_tool


class TestToolsQualifiedReferences(unittest.TestCase):
    def setUp(self) -> None:
        fixture = tempfile.TemporaryDirectory(dir=".", prefix=".qualified-references-")
        self.addCleanup(fixture.cleanup)
        self.workspace = Path(fixture.name)

    def query(self, action: str, *, ctx: ToolContext | None = None) -> dict[str, Any]:
        return execute_tool(
            "code_intel",
            {"action": action, "symbol": "Widget.build"},
            ctx if ctx is not None else ToolContext(workspace_root=self.workspace),
        )

    def test_python_qualified_references_match_declaration_and_code_not_text(self) -> None:
        lines = [
            "class Widget:",
            "    @classmethod",
            "    async def build(cls):",
            "        return cls()",
            "",
            "Widget.build(); Widget.build()",
            "Widget().build()",
            "builder = (",
            "    Widget",
            "    .build",
            ")",
            "class Other:",
            "    def build(self): pass",
            "Other.build()",
            "other.build()",
            "namespace.Widget.build()",
            "# Widget.build()",
            "example = 'Widget.build()'",
            'banner = """',
            "Widget.build()",
            '"""',
        ]
        (self.workspace / "widget.py").write_bytes("\r\n".join(lines).encode("utf-8"))

        symbol = self.query("find_symbol")
        self.assertTrue(symbol["ok"], symbol)
        self.assertEqual(
            [(hit["name"], hit["start_line"]) for hit in symbol["data"]["matches"]],
            [("Widget.build", 3)],
        )
        refs = self.query("find_references")
        self.assertTrue(refs["ok"], refs)
        hits = refs["data"]["matches"]
        expected = {
            3: "ast_definition", 6: "ast_reference", 7: "ast_reference",
            10: "ast_reference", 16: "lexical_candidate",
        }
        self.assertEqual([hit["line"] for hit in hits], list(expected))
        self.assertEqual(refs["data"]["total_matches"], len(expected))
        self.assertEqual(hits[0]["anchor"], symbol["data"]["matches"][0]["anchor"])
        for hit in hits:
            row = hit["line"]
            digest = blake2b(lines[row - 1].encode("utf-8"), digest_size=1).hexdigest()
            self.assertEqual(hit["anchor"], f"{row}:{digest}")
            self.assertEqual(hit["match_kind"], expected[row])
            self.assertEqual(hit["is_definition"], row == 3)

    def test_non_python_and_unparseable_python_are_lexical_candidates(self) -> None:
        (self.workspace / "broken.py").write_text(
            "Widget.build(\n# Widget.build()\nOther.build()\n", encoding="utf-8",
        )
        (self.workspace / "ui.ts").write_text(
            "Widget.build();\nconst label = 'Widget.build';\nWidget.builder();\n", encoding="utf-8",
        )

        refs = self.query("find_references")
        self.assertTrue(refs["ok"], refs)
        self.assertEqual(
            [
                (hit["path"], hit["line"], hit["match_kind"], hit["is_definition"])
                for hit in refs["data"]["matches"]
            ],
            [
                ("broken.py", 1, "lexical_candidate", False),
                ("broken.py", 2, "lexical_candidate", False),
                ("ui.ts", 1, "lexical_candidate", False),
                ("ui.ts", 2, "lexical_candidate", False),
            ],
        )

    def test_stub_declaration_and_uses_respect_fence_and_match_cap(self) -> None:
        (self.workspace / "widget.pyi").write_text(
            "class Widget:\n    def build(self) -> None: ...\nWidget.build()\n# Widget.build\n",
            encoding="utf-8",
        )
        (self.workspace / "outside.py").write_text("Widget.build()\n", encoding="utf-8")
        ctx = ToolContext(
            workspace_root=self.workspace,
            allowed_paths=("widget.pyi",),
            max_search_matches=1,
        )

        refs = self.query("find_references", ctx=ctx)
        self.assertTrue(refs["ok"], refs)
        self.assertTrue(refs["truncated"])
        self.assertEqual(refs["data"]["match_count"], 1)
        self.assertEqual(refs["data"]["total_matches"], 2)
        (hit,) = refs["data"]["matches"]
        self.assertEqual((hit["path"], hit["line"], hit["is_definition"]), ("widget.pyi", 2, True))
