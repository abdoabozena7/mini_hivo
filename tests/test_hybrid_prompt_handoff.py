"""Offline tests for literal dispatch packets and role-specific prompt contracts."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from hivo.hybrid.prompts import (
    build_orchestrator_system_prompt,
    build_worker_system_prompt,
    format_worker_task_prompt,
)
from hivo.tools import ERR_TOOL_SCHEMA, ToolContext, create_tool_binding


class TestHybridPromptHandoff(unittest.TestCase):
    def test_literal_packet_creates_exact_bytes_and_blank_task_does_not_dispatch(self) -> None:
        task = "\r\n\tWrite the literal context to the target.  \r\n\r\n"
        with tempfile.TemporaryDirectory(prefix=".prompt-handoff-", dir=".") as workdir:
            root = Path(workdir).resolve()
            captured = []

            def dispatch(packet: dict) -> dict:
                # Script the worker from only the prompt it receives, not the original request.
                prompt = format_worker_task_prompt(packet)
                captured.append((packet, prompt))
                content = prompt.partition("\n\nCONTEXT:\n")[2]
                worker = orchestrator.spawn_worker_binding(packet)
                path = packet["target_files"][0]
                write, _ = worker.execute_call("write_file", {"path": path, "content": content})
                return {"status": "done" if write["ok"] else "failed", "error": write["error"]}

            orchestrator = create_tool_binding(
                "orchestrator", context=ToolContext(workspace_root=root, worker_dispatcher=dispatch)
            )
            fixtures = (
                ("lines.txt", "    first  \r\n\tsecond \r\n\r\n"),
                ("no-newline.txt", "    final \u03a9 \t"),
                ("blanks.txt", " \r\n\t"),
            )
            for path, literal in fixtures:
                with self.subTest(path=path):
                    [(_, result, _)] = orchestrator.execute_response({
                        "tool_calls": [{"function": {
                            "name": "dispatch_worker",
                            "arguments": json.dumps({"task": task, "target_files": [path], "context": literal}),
                        }}],
                    })
                    self.assertTrue(result["ok"], result["error"])
                    self.assertEqual(result["data"]["status"], "done")
                packet, prompt = captured[-1]
                with self.subTest(path=path, boundary="dispatch"):
                    self.assertEqual(packet["task"], task)
                    self.assertEqual(packet["context"], literal)
                with self.subTest(path=path, boundary="prompt"):
                    self.assertEqual(prompt, f"TASK: {task}\n\nTARGET FILES: {path}\n\nCONTEXT:\n{literal}")
                with self.subTest(path=path, boundary="artifact"):
                    self.assertEqual((root / path).read_bytes(), literal.encode("utf-8"))

            refused, _ = orchestrator.execute_call(
                "dispatch_worker", {"task": " \r\n\t", "target_files": ["refused.txt"], "context": "data"}
            )
            self.assertFalse(refused["ok"])
            self.assertEqual(refused["error_code"], ERR_TOOL_SCHEMA)
            self.assertEqual(len(captured), len(fixtures))
            self.assertFalse((root / "refused.txt").exists())

    def test_dispatch_observation_preserves_optional_diff_metadata(self) -> None:
        raw_result = {"status": "done"}
        orchestrator = create_tool_binding(
            "orchestrator",
            context=ToolContext(workspace_root=Path.cwd(), worker_dispatcher=lambda _: raw_result),
        )
        args = {"task": "Change one block", "target_files": ["example.txt"]}
        cases = (
            ("+legacy\n", {}),
            ("", {"diff_truncated": True, "diff_original_chars": 159}),
            ("", {"diff_truncated": False, "diff_original_chars": 0}),
        )
        for diff, metadata in cases:
            with self.subTest(metadata=metadata):
                raw_result.update(unified_diff=diff, **metadata)
                result, observation = orchestrator.execute_call("dispatch_worker", args, wrap_untrusted=False)
                self.assertTrue(result["ok"], result["error"])
                self.assertEqual(json.loads(observation)["data"], result["data"])
                self.assertEqual(result["data"]["unified_diff"], diff)
                for key in ("diff_truncated", "diff_original_chars"):
                    if key in metadata:
                        self.assertIn(key, result["data"])
                        self.assertIs(type(result["data"][key]), type(metadata[key]))
                        self.assertEqual(result["data"][key], metadata[key])
                    else:
                        self.assertNotIn(key, result["data"])

    def test_worker_failure_metadata_is_typed_and_stays_inside_dispatch_data(self) -> None:
        diagnostic = {
            "error_code": "WORKER_POLICY_REJECTED",
            "termination_reason": "invalid_leaf_contract",
            "rolled_back": True,
        }
        cases = (
            (diagnostic, diagnostic),
            ({"rolled_back": False}, {"rolled_back": False}),
            ({"error_code": 10, "termination_reason": [], "rolled_back": "false"}, {}),
            ({}, {}),
        )
        for metadata, expected in cases:
            with self.subTest(metadata=metadata):
                orchestrator = create_tool_binding(
                    "orchestrator",
                    context=ToolContext(
                        workspace_root=Path.cwd(), worker_dispatcher=lambda _: {"status": "failed", **metadata}
                    ),
                )
                result, observation = orchestrator.execute_call(
                    "dispatch_worker", {"task": "Change one block", "target_files": ["example.txt"]},
                    wrap_untrusted=False,
                )
                self.assertTrue(result["ok"], result["error"])
                self.assertIsNone(result["error_code"])
                data = json.loads(observation)["data"]
                self.assertEqual(data["status"], "failed")
                self.assertEqual({key: data[key] for key in diagnostic if key in data}, expected)

    def test_worker_prompt_requires_terminal_json_only_in_grammar_mode(self) -> None:
        structured = build_worker_system_prompt(protocol="grammar_json")
        self.assertIn('{"tool": "<name>", "arguments": {...}}', structured)
        self.assertIn('{"final":"<one-sentence summary>"}', structured)
        self.assertNotIn("reply with one short sentence", structured.lower())
        for protocol in ("native", "xml_tags"):
            with self.subTest(protocol=protocol):
                prompt = build_worker_system_prompt(protocol=protocol)
                self.assertIn("reply with one short sentence", prompt.lower())
                self.assertNotIn('{"final"', prompt)

    def test_worker_prompt_only_skips_preliminary_read_for_known_absent_target(self) -> None:
        regular = build_worker_system_prompt()
        greenfield = build_worker_system_prompt(allow_create_without_read=True)
        self.assertNotIn("without a preliminary read", regular)
        self.assertIn("without a preliminary read", greenfield)
        for prompt in (regular, greenfield):
            self.assertIn("`read_file` first", prompt)
            self.assertIn("`NOT_FOUND`", prompt)
            self.assertIn("`overwrite: false`", prompt)
            self.assertIn("one contiguous block", prompt)
            self.assertIn("Hashline anchors", prompt)
            self.assertIn("Never overwrite an existing file", prompt)

    def test_orchestrator_prompt_requires_one_block_and_review_of_incomplete_diff(self) -> None:
        prompt = build_orchestrator_system_prompt(include_run_command=False)
        self.assertIn("one contiguous block", prompt)
        self.assertIn("fresh Hashline anchors", prompt)
        self.assertIn("`diff_truncated`", prompt)
        self.assertIn("do not accept a partial diff", prompt)
        self.assertNotIn("`run_command`", prompt)


if __name__ == "__main__":
    unittest.main()
