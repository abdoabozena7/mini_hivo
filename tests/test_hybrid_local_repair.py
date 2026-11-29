import hashlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from hivo.hybrid.local_repair import run_local_block_repair
from hivo.providers import ModelResponse


_PREFIX = b"\xef\xbb\xbf# keep caf\xc3\xa9 and trailing space \t\r\n"
_ORIGINAL_BLOCK = (
    "def classify(value):\n"
    "    if value >= 0:\n"
    "        return 'inside'\n"
    "    return 'outside'"
)
_WRONG_BLOCK = _ORIGINAL_BLOCK.replace(">= 0", "> 0")
_CORRECT_BLOCK = (
    "def classify(value):\n"
    "    if value == 0:\n"
    "        return 'neutral'\n"
    "    if value > 0:\n"
    "        return 'inside'\n"
    "    return 'outside'"
)
_SUFFIX = b"\n# unmoved suffix\rkeep = 'untouched' \t"
_TASK = "Repair classify so zero is neutral; keep the positive and negative behaviors."
_PRIVATE_DIAGNOSTIC = "private oracle: input vector (-712, 0, 833), assertion and expected outputs"


def _assemble(source):
    return _PREFIX + source.replace("\n", "\r\n").encode("utf-8") + b"\r\n" + _SUFFIX


def _reply(source, *, finish_reason="stop"):
    return ModelResponse(content=f"```python\n{source}\n```", finish_reason=finish_reason)


class _ScriptedClient:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def chat(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        return next(self.responses)


class LocalBlockRepairTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=Path.cwd(), prefix=".local-repair-test-")
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.target = self.root / "classify.py"
        self.original = _assemble(_ORIGINAL_BLOCK)
        self.target.write_bytes(self.original)
        (self.root / "keep.txt").write_bytes(b"untouched \r\n")

    def _run(self, checker, **kwargs):
        options = {
            "target_file": self.target.name,
            "start_line": 2,
            "end_line": 5,
            "check": checker,
            "model": "scripted:local",
        } | kwargs
        return run_local_block_repair(self.root, _TASK, **options)

    def _no_check(self, _candidate):
        self.fail("A candidate that never crossed the validation gates was graded.")

    @staticmethod
    def _behavior(candidate):
        # Only known scripted fixture code is executed by this independent test oracle.
        namespace = {}
        exec(compile(candidate, "fixture.py", "exec"), namespace)
        return [namespace["classify"](value) for value in (-712, 0, 833)]

    def _assert_files(self, expected):
        self.assertEqual(self.target.read_bytes(), expected)
        self.assertEqual((self.root / "keep.txt").read_bytes(), b"untouched \r\n")
        self.assertEqual({file.name for file in self.root.iterdir()}, {self.target.name, "keep.txt"})

    def test_wrong_branch_is_rejected_then_actual_diff_guides_checked_commit(self):
        client = _ScriptedClient(_reply(_WRONG_BLOCK), _reply(_CORRECT_BLOCK))
        graded = []
        expected = ["outside", "neutral", "inside"]

        def verify(candidate):
            graded.append((candidate, self.target.read_bytes()))
            return None if self._behavior(candidate) == expected else _PRIVATE_DIAGNOSTIC

        with patch("hivo.hybrid.local_repair.create_client", return_value=client) as factory:
            result = self._run(verify, expected_source_sha256=hashlib.sha256(self.original).hexdigest())

        self.assertEqual(result.status, "verified", result.error)
        corrected = _assemble(_CORRECT_BLOCK)
        self.assertEqual(graded, [(_assemble(_WRONG_BLOCK), self.original), (corrected, self.original)])
        self._assert_files(corrected)
        self.assertEqual(self._behavior(self.target.read_bytes()), expected)
        self.assertEqual(result.source_sha256, hashlib.sha256(self.original).hexdigest())
        self.assertEqual(result.artifact_sha256, hashlib.sha256(corrected).hexdigest())
        self.assertEqual([attempt.outcome for attempt in result.attempts], ["checker_rejected", "accepted"])

        config = factory.call_args.args[0]
        self.assertEqual((config.provider_type, config.model, config.think), ("ollama", "scripted:local", False))
        (initial, first_options), (retry, retry_options) = client.calls
        for messages, call_options in ((initial, first_options), (retry, retry_options)):
            self.assertIsNone(call_options["tools"])
            self.assertFalse(call_options["think"])
            self.assertIn(_TASK, str(messages))
            self.assertNotIn(_PRIVATE_DIAGNOSTIC, str(messages))
            self.assertNotIn("unmoved suffix", str(messages))
            self.assertNotIn("keep caf", str(messages))
        self.assertEqual(first_options["deadline_monotonic"], retry_options["deadline_monotonic"])
        self.assertEqual(first_options["temperature"], 0)
        self.assertEqual(retry_options["temperature"], 0.3)
        self.assertEqual([attempt.temperature for attempt in result.attempts], [0, 0.3])
        rejected_diff = result.attempts[0].unified_diff
        self.assertIn("-    if value >= 0:", rejected_diff)
        self.assertIn("+    if value > 0:", rejected_diff)
        self.assertTrue(any(rejected_diff in message["content"] for message in retry))
        self.assertTrue(all(rejected_diff not in message["content"] for message in initial))
        self.assertNotIn(_PRIVATE_DIAGNOSTIC, str(result))

    def test_repeated_rejections_stop_at_attempt_budget_without_a_write(self):
        long_wrong_block = _WRONG_BLOCK + "\n    # " + "x" * 3000
        client = _ScriptedClient(_reply(long_wrong_block), _reply(long_wrong_block))
        graded = []

        def reject(candidate):
            graded.append(candidate)
            self.assertEqual(self.target.read_bytes(), self.original)
            return _PRIVATE_DIAGNOSTIC

        with patch("hivo.hybrid.local_repair.create_client", return_value=client):
            result = self._run(reject, max_attempts=2)

        self.assertEqual((result.status, result.error_code), ("verification_failed", "ATTEMPTS_EXHAUSTED"))
        self.assertIsNone(result.artifact_sha256)
        self.assertEqual(graded, [_assemble(long_wrong_block)] * 2)
        self.assertEqual(len(client.calls), 2)
        for attempt in result.attempts:
            self.assertTrue(attempt.diff_truncated)
            self.assertLessEqual(len(attempt.unified_diff), 2000)
            self.assertIn("+    if value > 0:", attempt.unified_diff)
        self.assertNotIn("x" * 3000, str(client.calls[1]))
        self.assertNotIn(_PRIVATE_DIAGNOSTIC, str(client.calls[1]))
        self._assert_files(self.original)

    def test_prose_truncation_tool_calls_and_syntax_failure_are_not_graded(self):
        valid = _reply(_CORRECT_BLOCK)
        client = _ScriptedClient(
            ModelResponse(content=f"Here is the repair:\n{valid.content}", finish_reason="stop"),
            _reply(_CORRECT_BLOCK, finish_reason="length"),
            ModelResponse(content=valid.content, finish_reason="stop", tool_calls=({"function": {}},)),
            _reply("def classify(value):\n    return ("),
        )
        with patch("hivo.hybrid.local_repair.create_client", return_value=client):
            result = self._run(self._no_check, max_attempts=4)

        self.assertIsNone(result.artifact_sha256)
        self.assertEqual(
            [attempt.outcome for attempt in result.attempts],
            ["invalid_response", "invalid_response", "invalid_response", "syntax_rejected"],
        )
        self._assert_files(self.original)

    def test_stale_host_approval_cannot_contact_model(self):
        reviewed = hashlib.sha256(self.original).hexdigest()
        newer = self.original.replace(b"untouched", b"different")
        self.target.write_bytes(newer)
        with patch("hivo.hybrid.local_repair.create_client") as factory:
            result = self._run(self._no_check, expected_source_sha256=reviewed)

        factory.assert_not_called()
        self.assertEqual(result.error_code, "STALE_APPROVAL")
        self.assertEqual(result.attempts, ())
        self.assertIsNone(result.artifact_sha256)
        self._assert_files(newer)

    def test_checker_pass_cannot_overwrite_concurrent_source_revision(self):
        newer = self.original.replace(b"untouched", b"changed!!")
        client = _ScriptedClient(_reply(_CORRECT_BLOCK))
        checked = []

        def revise_source(candidate):
            checked.append(candidate)
            self.target.write_bytes(newer)
            return None

        with patch("hivo.hybrid.local_repair.create_client", return_value=client):
            result = self._run(revise_source)

        self.assertEqual(checked, [_assemble(_CORRECT_BLOCK)])
        self.assertEqual(result.error_code, "STALE_SOURCE")
        self.assertIsNone(result.artifact_sha256)
        self._assert_files(newer)

    def test_late_checker_success_cannot_commit(self):
        clock = [10.0]
        client = _ScriptedClient(_reply(_CORRECT_BLOCK))

        def late(_candidate):
            clock[0] = 12.0
            return None

        with (
            patch("hivo.hybrid.local_repair.time", SimpleNamespace(monotonic=lambda: clock[0])),
            patch("hivo.hybrid.local_repair.create_client", return_value=client),
        ):
            result = self._run(late, max_elapsed_sec=2)

        self.assertEqual(client.calls[0][1]["deadline_monotonic"], 12.0)
        self.assertEqual(result.error_code, "DEADLINE_EXCEEDED")
        self.assertIsNone(result.artifact_sha256)
        self._assert_files(self.original)

    def test_out_of_scope_invalid_and_nonlocal_inputs_are_refused_pre_request(self):
        with patch("hivo.hybrid.local_repair.create_client") as factory:
            for overrides in (
                {"base_url": "http://example.test:11434"},
                {"target_file": r"..\classify.py"},
                {"target_file": str(self.target)},
                {"target_file": ".env"},
                {"target_file": "new.py"},
                {"end_line": 99},
                {"check": None},
            ):
                with self.subTest(overrides=overrides), self.assertRaises((ValueError, OSError)):
                    self._run(self._no_check, **overrides)
            factory.assert_not_called()
        self._assert_files(self.original)
