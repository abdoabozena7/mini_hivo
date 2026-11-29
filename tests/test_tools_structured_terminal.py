"""Offline tests for terminal responses and strict tool/terminal separation."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import unittest

from hivo.tools import ALL_TOOLS, ERR_TOOL_SCHEMA, ToolContext, ToolProtocolAdapter


class TestToolsStructuredTerminal(unittest.TestCase):
    def test_terminal_variant_remains_available_without_active_tools(self) -> None:
        adapter = ToolProtocolAdapter("grammar_json")
        for specs in ((), (ALL_TOOLS["read_file"], ALL_TOOLS["write_file"])):
            with self.subTest(tools=[spec.name for spec in specs]):
                rendered = adapter.render_tools(specs)
                schema = rendered["json_schema"]
                self.assertEqual(schema["type"], "object")
                variants = schema["oneOf"]
                self.assertEqual(len(variants), len(specs) + 1)
                terminal = next(variant for variant in variants if "final" in variant["properties"])
                self.assertEqual(terminal["properties"], {"final": {"type": "string"}})
                self.assertEqual(terminal["required"], ["final"])
                self.assertFalse(terminal["additionalProperties"])
                tool_variants = {
                    variant["properties"]["tool"]["const"]: variant
                    for variant in variants if variant is not terminal
                }
                self.assertEqual(set(tool_variants), {spec.name for spec in specs})
                for spec in specs:
                    variant = tool_variants[spec.name]
                    self.assertEqual(variant["required"], ["tool", "arguments"])
                    self.assertFalse(variant["additionalProperties"])
                    self.assertEqual(variant["properties"]["arguments"], spec.parameters)

                rules = dict(line.split(" ::= ", 1) for line in rendered["grammar"].splitlines())
                root_branches = rules["root"].split(" | ")
                self.assertEqual(len(root_branches), len(specs) + 1)
                terminal_rule = next(rules[rule] for rule in root_branches if r'\"final\"' in rules[rule])
                self.assertRegex(terminal_rule, r"\bstring\b")
                self.assertNotIn(r'\"arguments\"', terminal_rule)
                self.assertIn('{"final":', rendered["prompt_instructions"])

    def test_exported_schemas_cannot_mutate_spawn_time_specs(self) -> None:
        spec = ALL_TOOLS["read_file"]
        for protocol in ("grammar_json", "native"):
            with self.subTest(protocol=protocol):
                adapter = ToolProtocolAdapter(protocol)
                params = deepcopy(spec.parameters)
                local_spec = replace(spec, parameters=params)
                rendered = adapter.render_tools((local_spec,))
                if protocol == "grammar_json":
                    properties = next(
                        variant["properties"] for variant in rendered["json_schema"]["oneOf"]
                        if "tool" in variant["properties"]
                    )
                    exported_params = properties["arguments"]
                else:
                    exported_params = rendered["tools"][0]["function"]["parameters"]
                exported_params["properties"]["path"]["type"] = "integer"
                exported_params["required"].clear()
                self.assertEqual(params, spec.parameters)
                self.assertNotEqual(rendered, adapter.render_tools((local_spec,)))

    def test_only_exact_json_terminal_is_not_a_tool_or_parse_error(self) -> None:
        adapter = ToolProtocolAdapter("grammar_json")
        for raw, summary in (
            ('{"final":"Done.\\nReviewed."}', "Done.\nReviewed."),
            ({"final": ""}, ""),
            ('```json\n{"final": "Done."}\n```', "Done."),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(adapter.final_response(raw), summary)
                self.assertEqual(adapter.parse_response(raw), [])

        for raw in (
            "Done.",
            " ",
            "[]",
            '{"final":"Done."} trailing text',
            '{"final":',
            '{"final":"first","final":"last"}',
            '{"final": NaN}',
            {"final": None},
            {"final": ["Done."]},
            {"final": "Done.", "extra": False},
            {"final": "Done.", "tool": "read_file", "arguments": {"path": "target.txt"}},
            [{"final": "Done."}],
        ):
            with self.subTest(raw=raw):
                self.assertIsNone(adapter.final_response(raw))
                calls = adapter.parse_response(raw)
                self.assertEqual(len(calls), 1)
                self.assertIsNotNone(calls[0].parse_error)

    def test_nonterminal_calls_still_use_real_allowlist_and_arg_validation(self) -> None:
        adapter = ToolProtocolAdapter("grammar_json")
        own_test = Path(__file__).resolve()
        ctx = ToolContext(workspace_root=own_test.parent)
        allowed = (ALL_TOOLS["read_file"],)
        valid = json.dumps({"tool": "read_file", "arguments": {"path": own_test.name, "end_line": 1}})
        self.assertIsNone(adapter.final_response(valid))
        (call,) = adapter.parse_response(valid)
        envelope = adapter.execute_parsed_call(call, ctx, allowed_specs=allowed)
        self.assertTrue(envelope["ok"])
        self.assertEqual(
            envelope["data"]["content"].split("| ", 1)[1],
            own_test.read_text(encoding="utf-8").splitlines()[0],
        )

        for raw in (
            {"tool": "read_file", "arguments": {"path": 7}},
            {"tool": "read_file", "arguments": {"path": own_test.name, "extra": 7}},
            {"tool": "code_intel", "arguments": {"action": "outline", "path": own_test.name}},
        ):
            with self.subTest(raw=raw):
                self.assertIsNone(adapter.final_response(raw))
                (call,) = adapter.parse_response(raw)
                self.assertIsNone(call.parse_error)
                envelope = adapter.execute_parsed_call(call, ctx, allowed_specs=allowed)
                self.assertFalse(envelope["ok"])
                self.assertEqual(envelope["error_code"], ERR_TOOL_SCHEMA)

    def test_native_and_xml_text_is_terminal_only_without_tool_output(self) -> None:
        native = ToolProtocolAdapter("native")
        self.assertEqual(native.final_response({"content": "Done.", "tool_calls": []}), "Done.")
        native_call = {"function": {"name": "read_file", "arguments": {"path": "target.txt"}}}
        native_reply = {"content": "Reading.", "tool_calls": [native_call]}
        self.assertIsNone(native.final_response(native_reply))
        self.assertEqual([call.name for call in native.parse_response(native_reply)], ["read_file"])
        self.assertIsNone(native.final_response({"content": "Done.", "tool_calls": "invalid"}))

        xml = ToolProtocolAdapter("xml_tags")
        self.assertEqual(xml.final_response("Done."), "Done.")
        xml_call = '<tool_call>{"name":"read_file","arguments":{"path":"target.txt"}}</tool_call>'
        self.assertIsNone(xml.final_response(f"Reading. {xml_call}"))
        self.assertEqual([call.name for call in xml.parse_response(xml_call)], ["read_file"])
        self.assertIsNotNone(xml.parse_response("<tool_call>{bad}</tool_call>")[0].parse_error)
        for raw in (None, " ", "<tool_call>{bad}</tool_call>", "Reading. <tool_call", "</tool_call>"):
            with self.subTest(raw=raw):
                self.assertIsNone(xml.final_response(raw))


if __name__ == "__main__":
    unittest.main()
