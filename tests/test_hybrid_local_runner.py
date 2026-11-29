import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from hivo.hybrid.local import run_local_task
from hivo.providers import ModelResponse
from scripts.run_local_hivo import main


def write_reply(path, content):
    return ModelResponse(
        tool_calls=({
            "id": "test-write",
            "function": {"name": "write_file", "arguments": {"path": path, "content": content}},
        },),
        finish_reason="tool_calls",
    )


class ScriptedClient:
    def __init__(self, path, content="local\n"):
        self._responses = iter([write_reply(path, content), ModelResponse(content="Done.", finish_reason="stop")])
        self.calls = 0

    def chat(self, _messages, **kwargs):
        assert kwargs["think"] is False
        assert {tool["function"]["name"] for tool in kwargs["tools"]} == {"read_file", "edit_file", "write_file"}
        self.calls += 1
        return next(self._responses)


class LocalRunnerTests(unittest.TestCase):
    def test_prompt_file_removes_encoding_marker_without_trimming_literal_content(self):
        for marker in (b"", b"\xef\xbb\xbf"):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                workspace = root / "candidate"
                workspace.mkdir()
                prompt = root / "prompt.txt"
                exact = "Create response.txt with this text:  \ufeff\n\n"
                prompt.write_bytes(marker + exact.encode("utf-8"))
                result = SimpleNamespace(status="unverified", target_file="response.txt", error=None)
                with (
                    patch("scripts.run_local_hivo.run_local_task", return_value=result) as run,
                    patch("scripts.run_local_hivo.asdict", return_value={"status": "unverified"}),
                ):
                    status = main([
                        "--workspace", str(workspace), "--prompt-file", str(prompt), "--target", "response.txt",
                        "--model", "test:local", "--json-report", str(root / "receipt.json"),
                    ])
                self.assertEqual(status, 3)
                self.assertEqual(run.call_args.args[1], exact)

    def test_candidate_bytes_and_external_checker_are_distinct_from_completion(self):
        for expected, checked_status in [(None, "unverified"), (b"other", "verification_failed"), (b"local\n", "verified")]:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                (root / "keep.txt").write_bytes(b"untouched\r\n")
                responses = ScriptedClient("answer.txt")
                checks = []

                def verify(data):
                    checks.append(data)
                    return None if data == expected else "Not the requested bytes."

                with patch("hivo.hybrid.local.create_client", return_value=responses) as client:
                    result = run_local_task(
                        root, "Create answer.txt containing one line.\n",
                        target_file="answer.txt", model="pinned:local",
                        check=verify if expected is not None else None, protocol="native",
                    )

                self.assertEqual(result.status, checked_status)
                self.assertEqual(client.call_args.args[0].provider_type, "ollama")
                self.assertEqual(responses.calls, 1 if checked_status == "verified" else 2)
                self.assertEqual(checks, [b"local\n"] if expected is not None else [])
                if checked_status == "verified":
                    self.assertEqual(result.worker.termination_reason, "candidate_verified")
                self.assertEqual((root / "answer.txt").read_bytes(), b"local\n")
                self.assertEqual((root / "keep.txt").read_bytes(), b"untouched\r\n")
                self.assertEqual(set(p.name for p in root.iterdir()), {"answer.txt", "keep.txt"})

    def test_target_fence_and_nonlocal_address_are_rejected(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            responses = ScriptedClient("unrelated.txt")
            with patch("hivo.hybrid.local.create_client", return_value=responses) as client:
                with self.assertRaisesRegex(ValueError, "loopback"):
                    run_local_task(root, "Write a file.", target_file="answer.txt", model="test",
                                   base_url="https://example.com")
                with self.assertRaisesRegex(ValueError, "non-cloud"):
                    run_local_task(root, "Write a file.", target_file="answer.txt", model="test:cloud")
                client.assert_not_called()
                result = run_local_task(root, "Write a file.", target_file="answer.txt", model="test", protocol="native")
            self.assertEqual(result.status, "failed")
            self.assertIsNone(result.artifact_sha256)
            self.assertFalse((root / "unrelated.txt").exists())

    def test_syntax_failure_rolls_back_before_the_external_checker(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            responses = ScriptedClient("layout.css", "a {\n")

            def unexpected_check(_candidate):
                self.fail("A syntax-invalid draft must not reach external acceptance.")

            with patch("hivo.hybrid.local.create_client", return_value=responses):
                result = run_local_task(
                    root, "Create layout.css.", target_file="layout.css",
                    model="test", protocol="native", check=unexpected_check,
                )
            self.assertEqual(result.status, "failed")
            self.assertTrue(result.worker.rolled_back)
            self.assertFalse((root / "layout.css").exists())

    def test_structured_tool_route_requires_a_write_before_final(self):
        created = {"tool": "write_file", "arguments": {"path": "answer.txt", "content": "local\n"}}
        final = {"final": "Done."}
        for outputs, status in (([final], "failed"), ([created, final], "unverified")):
            with self.subTest(outputs=outputs), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                responses = iter(outputs)

                class StructuredClient:
                    def chat(self, _messages, **kwargs):
                        self_schema = kwargs["response_format"]
                        assert kwargs["tools"] is None and self_schema["oneOf"]
                        return ModelResponse(content=json.dumps(next(responses)), finish_reason="stop")

                with patch("hivo.hybrid.local.create_client", return_value=StructuredClient()):
                    result = run_local_task(
                        root, "Create answer.txt.", target_file="answer.txt", model="test", protocol="grammar_json",
                    )
                self.assertEqual(result.status, status)
                self.assertEqual((root / "answer.txt").is_file(), status == "unverified")

    def test_auto_drafts_direct_source_and_replaces_only_its_own_invalid_draft(self):
        body = b"value = 'first\\nsecond'\n\nprint(value)\n"
        outputs = iter([
            "```python\nprint(0)\n```\n```python\nprint(1)\n```",
            "```python\nvalue = 'first\n```",
            "```python\n" + body.decode("utf-8") + "```",
        ])
        graded = []

        class DraftClient:
            def chat(self, _messages, **kwargs):
                assert kwargs["tools"] is None
                assert kwargs["response_format"] is None
                return ModelResponse(content=next(outputs), finish_reason="stop")

        def verify(candidate):
            graded.append(candidate)
            return None if candidate == body else "Unexpected physical source bytes."

        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            (root / "keep.py").write_bytes(b"untouched = True\n")
            with patch("hivo.hybrid.local.create_client", return_value=DraftClient()) as client:
                with self.assertRaisesRegex(ValueError, "only allowed for a new file"):
                    run_local_task(root, "Edit keep.py.", target_file="keep.py", model="test", protocol="source_draft")
                client.assert_not_called()
                result = run_local_task(root, "Create answer.py.", target_file="answer.py", model="test", check=verify)
            self.assertEqual(result.status, "verified")
            self.assertEqual(graded, [body])
            self.assertEqual((root / "answer.py").read_bytes(), body)
            self.assertEqual((root / "keep.py").read_bytes(), b"untouched = True\n")
            self.assertEqual(result.worker.turns, 3)
