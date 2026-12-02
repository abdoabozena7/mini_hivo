import hashlib
import json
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
_PUBLIC_OBLIGATION = "Zero must have a distinct result; positive and negative results must stay unchanged."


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

    def _assert_focused_block(self, prompt, block, *, fence=b"```", closing_separator=b""):
        label = f"Current (buggy) block (data only; {len(block)} UTF-8 bytes):\n".encode("utf-8")
        self.assertIn(label + fence + b"\n" + block + closing_separator + fence + b"\n\n", prompt.encode("utf-8"))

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
            self.assertTrue(messages[-1]["content"].startswith(_TASK + "\n\nAuthorized target:"))
            self.assertIn("Original source (data only):\n| def classify(value):", messages[-1]["content"])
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

    def test_opt_in_retry_uses_public_obligation_without_replaying_rejected_diff(self):
        wrong, correct = _assemble(_WRONG_BLOCK), _assemble(_CORRECT_BLOCK)
        client = _ScriptedClient(_reply(_WRONG_BLOCK), _reply(_WRONG_BLOCK), _reply(_CORRECT_BLOCK))
        observed = []
        expected = ["outside", "neutral", "inside"]

        def verify(candidate):
            observed.append(("check", candidate, self.target.read_bytes()))
            return None if self._behavior(candidate) == expected else _PRIVATE_DIAGNOSTIC

        def feedback(candidate):
            observed.append(("feedback", candidate, self.target.read_bytes()))
            return _PUBLIC_OBLIGATION

        with patch("hivo.hybrid.local_repair.create_client", return_value=client):
            result = self._run(verify, public_retry_feedback=feedback)

        self.assertEqual(result.status, "verified", result.error)
        self.assertEqual(
            observed,
            [("check", wrong, self.original), ("feedback", wrong, self.original), ("check", correct, self.original)],
        )
        self.assertEqual([attempt.outcome for attempt in result.attempts], [
            "checker_rejected", "checker_rejected", "accepted",
        ])
        self._assert_files(correct)
        self.assertEqual(self._behavior(self.target.read_bytes()), expected)
        self.assertNotIn(_PRIVATE_DIAGNOSTIC, str(result))
        self.assertIn("+    if value > 0:", result.attempts[0].unified_diff)
        self.assertEqual(result.attempts[0].unified_diff, result.attempts[1].unified_diff)
        current_block = self.original[len(_PREFIX):-len(_SUFFIX)]
        desired = "Desired behavior (authoritative):\n" + _TASK
        for i, (messages, _) in enumerate(client.calls):
            prompt = messages[-1]["content"]
            self.assertIn("Authorized target: classify.py lines 2-5 inclusive", prompt)
            self._assert_focused_block(prompt, current_block)
            self.assertNotIn("| ", str(messages))
            if i:
                self.assertTrue(prompt.endswith(desired + "\nPublic behavior requirement: " + _PUBLIC_OBLIGATION))
            else:
                self.assertTrue(prompt.endswith(desired))
                self.assertNotIn(_PUBLIC_OBLIGATION, prompt)
            self.assertEqual(prompt.count(_TASK), 1)
            self.assertNotIn("if value > 0:", prompt)
            self.assertNotIn(_PRIVATE_DIAGNOSTIC, prompt)
            self.assertNotIn("keep caf", prompt)
            self.assertNotIn("unmoved suffix", prompt)

    def test_opt_in_unchanged_and_naked_return_retry_with_exact_indent(self):
        indent = "\t "
        unchanged = indent + "return 'inside'"
        naked = "return 'neutral' if value == 0 else 'inside'"
        block = "def classify(value):\n\t if value < 0:\n\t  return 'outside'\n" + unchanged
        original = _assemble(block)
        correct = _assemble(block.removesuffix(unchanged) + indent + naked)
        self.target.write_bytes(original)
        client = _ScriptedClient(_reply(unchanged), _reply(unchanged), _reply(naked), _reply(indent + naked))
        checked = []

        def verify(candidate):
            checked.append(candidate)
            return None if self._behavior(candidate) == ["outside", "neutral", "inside"] else _PRIVATE_DIAGNOSTIC

        with patch("hivo.hybrid.local_repair.create_client", return_value=client):
            result = self._run(
                verify, start_line=5, end_line=5, max_attempts=4, public_retry_feedback=self._no_check,
            )

        self.assertEqual(result.status, "verified", result.error)
        self.assertEqual([attempt.outcome for attempt in result.attempts], [
            "unchanged", "unchanged", "syntax_rejected", "accepted",
        ])
        self.assertEqual(checked, [correct])
        self.assertIn("+" + naked, result.attempts[2].unified_diff)
        for i, (messages, _) in enumerate(client.calls[1:], 1):
            prompt = messages[-1]["content"]
            self.assertIn("leading whitespace", prompt)
            self.assertIn(json.dumps(indent), prompt)
            self._assert_focused_block(prompt, (unchanged + "\r\n").encode("utf-8"))
            self.assertTrue(prompt.endswith("Desired behavior (authoritative):\n" + _TASK))
            self.assertNotIn("if value < 0:", prompt)
            self.assertNotIn(naked, prompt)
            if i < 3:
                self.assertIn("No progress", prompt)
        self._assert_files(correct)

    def test_focused_source_fence_does_not_collide_or_change_reply_format(self):
        block = (
            b'def classify(value):\r\n    """caf\xc3\xa9\r'
            b"````\n| This pipe is source data.\r\n"
            b'    """\r\n    return "inside"'
        )
        original = _PREFIX + block
        self.target.write_bytes(original)
        client = _ScriptedClient(ModelResponse(
            content=f"`````python\n{_CORRECT_BLOCK}\n`````", finish_reason="stop",
        ))
        with patch("hivo.hybrid.local_repair.create_client", return_value=client):
            result = self._run(self._no_check, end_line=7, max_attempts=1, public_retry_feedback=self._no_check)

        self.assertEqual([attempt.outcome for attempt in result.attempts], ["invalid_response"])
        self.assertIsNone(result.artifact_sha256)
        prompt = client.calls[0][0][-1]["content"]
        self._assert_focused_block(prompt, block, fence=b"`````", closing_separator=b"\n")
        self.assertTrue(prompt.endswith("Desired behavior (authoritative):\n" + _TASK))
        self.assertNotIn("keep caf", prompt)
        self._assert_files(original)

    def test_focused_source_fence_counts_toward_prompt_budget(self):
        original = _PREFIX + b"# " + b"`" * 300 + b"\r\n"
        self.target.write_bytes(original)
        client = _ScriptedClient(_reply(_CORRECT_BLOCK, finish_reason="length"))
        with patch("hivo.hybrid.local_repair.create_client", return_value=client) as factory:
            result = self._run(
                self._no_check, end_line=2, max_attempts=1, num_ctx=512, max_tokens=112,
                public_retry_feedback=self._no_check,
            )

        self.assertEqual(result.error_code, "PROMPT_BUDGET_EXCEEDED")
        factory.assert_not_called()
        self.assertEqual(result.attempts, ())
        self._assert_files(original)

    def test_invalid_or_raising_public_feedback_blocks_retry_without_leaking_details(self):
        def raises(_candidate):
            raise RuntimeError(_PRIVATE_DIAGNOSTIC)

        for feedback in (lambda _: _PRIVATE_DIAGNOSTIC + "\nsecond line", lambda _: "x" * 321, lambda _: False, raises):
            with self.subTest(feedback=feedback):
                client = _ScriptedClient(_reply(_WRONG_BLOCK))
                with patch("hivo.hybrid.local_repair.create_client", return_value=client):
                    result = self._run(lambda _: _PRIVATE_DIAGNOSTIC, public_retry_feedback=feedback)

                self.assertEqual((result.status, result.error_code), ("failed", "PUBLIC_RETRY_FEEDBACK_ERROR"))
                self.assertEqual(len(client.calls), 1)
                self.assertIsNone(result.artifact_sha256)
                self.assertNotIn(_PRIVATE_DIAGNOSTIC, str(result) + str(client.calls))
                self._assert_files(self.original)

    def test_valid_but_oversized_serialized_retry_is_not_sent(self):
        client = _ScriptedClient(_reply(_WRONG_BLOCK))
        feedback = _PUBLIC_OBLIGATION.ljust(320, "\\")
        with patch("hivo.hybrid.local_repair.create_client", return_value=client):
            result = self._run(
                lambda _: _PRIVATE_DIAGNOSTIC, num_ctx=512, max_tokens=112,
                public_retry_feedback=lambda _: feedback,
            )

        self.assertEqual((result.status, result.error_code), ("failed", "PROMPT_BUDGET_EXCEEDED"))
        self.assertEqual(len(client.calls), 1)
        self.assertEqual([attempt.outcome for attempt in result.attempts], ["checker_rejected"])
        self.assertIsNone(result.artifact_sha256)
        self._assert_files(self.original)

    def test_public_feedback_cannot_bypass_stale_source_or_deadline(self):
        for code in ("STALE_SOURCE", "DEADLINE_EXCEEDED"):
            with self.subTest(code=code):
                client = _ScriptedClient(_reply(_WRONG_BLOCK))
                clock = [10.0]
                self.target.write_bytes(self.original)
                expected = self.original if code == "DEADLINE_EXCEEDED" else self.original.replace(
                    b"untouched", b"changed!!",
                )

                def feedback(_candidate):
                    if code == "STALE_SOURCE":
                        self.target.write_bytes(expected)
                    else:
                        clock[0] = 12.0
                    return _PUBLIC_OBLIGATION

                with (
                    patch("hivo.hybrid.local_repair.time", SimpleNamespace(monotonic=lambda: clock[0])),
                    patch("hivo.hybrid.local_repair.create_client", return_value=client),
                ):
                    result = self._run(
                        lambda _: _PRIVATE_DIAGNOSTIC, max_elapsed_sec=2, public_retry_feedback=feedback,
                    )

                self.assertEqual(result.error_code, code)
                self.assertEqual(len(client.calls), 1)
                self.assertIsNone(result.artifact_sha256)
                self._assert_files(expected)

    def test_prose_truncation_tool_calls_and_syntax_failure_are_not_graded(self):
        valid = _reply(_CORRECT_BLOCK)
        replies = (
            ModelResponse(content=f"Here is the repair:\n{valid.content}", finish_reason="stop"),
            _reply(_CORRECT_BLOCK, finish_reason="length"),
            ModelResponse(content=valid.content, finish_reason="stop", tool_calls=({"function": {}},)),
            _reply("\n".join("| " + line for line in _CORRECT_BLOCK.splitlines())),
            _reply("def classify(value):\n    return ("),
        )
        for options in ({}, {"public_retry_feedback": self._no_check}):
            with self.subTest(focused=bool(options)):
                client = _ScriptedClient(*replies)
                with patch("hivo.hybrid.local_repair.create_client", return_value=client):
                    result = self._run(self._no_check, max_attempts=len(replies), **options)

                self.assertIsNone(result.artifact_sha256)
                self.assertEqual(
                    [attempt.outcome for attempt in result.attempts],
                    ["invalid_response", "invalid_response", "invalid_response", "syntax_rejected", "syntax_rejected"],
                )
                if options:
                    for messages, _ in client.calls:
                        prompt = messages[-1]["content"]
                        self.assertTrue(prompt.endswith("Desired behavior (authoritative):\n" + _TASK))
                        self.assertNotIn("Here is the repair:", prompt)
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
                {"public_retry_feedback": "not callable"},
            ):
                with self.subTest(overrides=overrides), self.assertRaises((ValueError, OSError)):
                    self._run(self._no_check, **overrides)
            factory.assert_not_called()
        self._assert_files(self.original)

    def test_invalid_context_lines_are_refused_pre_request(self):
        with patch("hivo.hybrid.local_repair.create_client") as factory:
            for invalid in (-1, 21, True, False, "2", 1.5, None):
                with self.subTest(context_lines=invalid), self.assertRaises(ValueError):
                    self._run(self._no_check, context_lines=invalid, public_retry_feedback=self._no_check)
            factory.assert_not_called()
        self._assert_files(self.original)

    def test_repeated_checker_rejected_candidate_skips_duplicate_grading_and_warns_no_progress(self):
        second_wrong_block = _ORIGINAL_BLOCK.replace(">= 0", "> 1")
        wrong_1 = _assemble(_WRONG_BLOCK)
        wrong_2 = _assemble(second_wrong_block)
        correct = _assemble(_CORRECT_BLOCK)
        second_obligation = "Inputs 0 and 1 must be distinguished according to the specification."
        client = _ScriptedClient(
            _reply(_WRONG_BLOCK),
            _reply(second_wrong_block),
            _reply(_WRONG_BLOCK),
            _reply(_CORRECT_BLOCK),
        )
        observed = []
        expected = ["outside", "neutral", "inside"]

        def verify(candidate):
            observed.append(("check", candidate))
            return None if self._behavior(candidate) == expected else _PRIVATE_DIAGNOSTIC

        def feedback(candidate):
            observed.append(("feedback", candidate))
            return _PUBLIC_OBLIGATION if candidate == wrong_1 else second_obligation

        with patch("hivo.hybrid.local_repair.create_client", return_value=client):
            result = self._run(verify, max_attempts=4, public_retry_feedback=feedback)

        self.assertEqual(result.status, "verified", result.error)
        self.assertEqual(
            observed,
            [
                ("check", wrong_1),
                ("feedback", wrong_1),
                ("check", wrong_2),
                ("feedback", wrong_2),
                ("check", correct),
            ],
        )
        self.assertEqual(
            [attempt.outcome for attempt in result.attempts],
            ["checker_rejected", "checker_rejected", "checker_rejected", "accepted"],
        )
        first_retry_prompt = client.calls[1][0][-1]["content"]
        second_retry_prompt = client.calls[2][0][-1]["content"]
        third_retry_prompt = client.calls[3][0][-1]["content"]
        self.assertIn(
            "Previous attempt: The assembled file did not pass the independent behavior check.",
            first_retry_prompt,
        )
        self.assertTrue(first_retry_prompt.endswith("Public behavior requirement: " + _PUBLIC_OBLIGATION))
        self.assertIn(
            "Previous attempt: The assembled file did not pass the independent behavior check.",
            second_retry_prompt,
        )
        self.assertNotIn("repeated an earlier rejected candidate", second_retry_prompt)
        self.assertTrue(second_retry_prompt.endswith("Public behavior requirement: " + second_obligation))
        self.assertIn(
            "Previous attempt: No progress: your replacement repeated an earlier rejected candidate. "
            "Return a different replacement.",
            third_retry_prompt,
        )
        self.assertTrue(third_retry_prompt.endswith("Public behavior requirement: " + _PUBLIC_OBLIGATION))
        self._assert_files(correct)

    def test_context_lines_shows_bounded_surrounding_lines_and_rejected_block_while_enforcing_block_delta(self):
        prefix = (
            b"\xef\xbb\xbf# outer header outside context window\r\n"
            b"def page_events(events, after, limit):\r\n"
            b"    ordered = sorted(events)\r\n"
        )
        buggy_block = (
            b"    start = 0\r\n"
            b"    if after is not None:\r\n"
            b"        start = ordered.index(after)\r\n"
        )
        suffix = (
            b"    if start < 0:\r\n"
            b"        raise ValueError('unknown cursor')\r\n"
            b"    return ordered[start : start + limit]\r\n"
        )
        original = prefix + buggy_block + suffix
        self.target.write_bytes(original)

        wrong_replacement = (
            "    start = 0\n"
            "    if after is not None:\n"
            "        start = ordered.index(after) if after in ordered else 0"
        )
        echoed_surrounding = (
            wrong_replacement
            + "\n    if start < 0:"
        )
        correct_replacement = (
            "    start = 0\n"
            "    if after is not None:\n"
            "        start = ordered.index(after) + 1 if after in ordered else -1"
        )
        task = "Advance past `after` exclusively when present, or set `start = -1` when `after` is unknown."

        def check_page(candidate):
            namespace = {}
            exec(compile(candidate, "page.py", "exec"), namespace)
            fn = namespace["page_events"]
            if fn([10, 2, 5], 2, 2) != [5, 10]:
                return _PRIVATE_DIAGNOSTIC
            try:
                fn([10, 2, 5], 99, 2)
            except ValueError:
                return None
            return _PRIVATE_DIAGNOSTIC

        client = _ScriptedClient(
            _reply(wrong_replacement),
            _reply(echoed_surrounding),
            _reply(correct_replacement),
        )
        with patch("hivo.hybrid.local_repair.create_client", return_value=client):
            result = run_local_block_repair(
                self.root,
                task,
                target_file=self.target.name,
                start_line=4,
                end_line=6,
                check=check_page,
                model="scripted:local",
                max_attempts=3,
                context_lines=2,
                public_retry_feedback=lambda _: "Exclusive cursor must advance by one and reject unknown cursors.",
            )

        self.assertEqual(result.status, "verified", result.error)
        self.assertEqual(
            [attempt.outcome for attempt in result.attempts],
            ["checker_rejected", "syntax_rejected", "accepted"],
        )
        expected_bytes = prefix + correct_replacement.replace("\n", "\r\n").encode("utf-8") + b"\r\n" + suffix
        self._assert_files(expected_bytes)

        first_prompt = client.calls[0][0][-1]["content"]
        before_label = (
            "Surrounding read-only lines before authorized range "
            "(CONTEXT ONLY — DO NOT include these lines in your reply):\n"
            "```\ndef page_events(events, after, limit):\n    ordered = sorted(events)\n```"
        )
        after_label = (
            "Surrounding read-only lines after authorized range "
            "(CONTEXT ONLY — DO NOT include these lines in your reply):\n"
            "```\n    if start < 0:\n        raise ValueError('unknown cursor')\n```"
        )
        self.assertIn(before_label, first_prompt)
        self.assertIn(after_label, first_prompt)
        self.assertLess(first_prompt.index(before_label), first_prompt.index("Current (buggy) block"))
        self.assertLess(first_prompt.index(after_label), first_prompt.index("Current (buggy) block"))
        self.assertIn("4-6", first_prompt)
        self.assertNotIn("outer header outside context window", first_prompt)
        self.assertNotIn("return ordered[start : start + limit]", first_prompt)
        self.assertNotIn("Rejected replacement from previous attempt", first_prompt)

        second_prompt = client.calls[1][0][-1]["content"]
        self.assertIn(before_label, second_prompt)
        self.assertIn(after_label, second_prompt)
        self.assertIn(
            "Rejected replacement from previous attempt (DO NOT repeat this exact code):\n"
            f"```\n{wrong_replacement.replace(chr(10), chr(13) + chr(10))}\r\n```",
            second_prompt,
        )
        self.assertNotIn(_PRIVATE_DIAGNOSTIC, second_prompt)

        # Even if candidate assembly tampered with surrounding lines, verify_block_delta blocks grading & writes.
        self.target.write_bytes(original)
        tampered_client = _ScriptedClient(_reply(correct_replacement))
        tampered_bytes = prefix.replace(b"ordered = sorted(events)", b"ordered = list(events)  ") + (
            correct_replacement.replace("\n", "\r\n").encode("utf-8") + b"\r\n" + suffix
        )
        with (
            patch("hivo.hybrid.local_repair.create_client", return_value=tampered_client),
            patch("hivo.hybrid.local_repair.replace_block", return_value=tampered_bytes),
        ):
            tampered = run_local_block_repair(
                self.root,
                task,
                target_file=self.target.name,
                start_line=4,
                end_line=6,
                check=self._no_check,
                model="scripted:local",
                max_attempts=1,
                context_lines=2,
                public_retry_feedback=self._no_check,
            )
        self.assertEqual([attempt.outcome for attempt in tampered.attempts], ["invalid_replacement"])
        self.assertIsNone(tampered.artifact_sha256)
        self._assert_files(original)

    def test_optional_context_and_rejected_snippet_omit_cleanly_when_tight_budget_is_reached(self):
        heavy_prefix = (b"# " + b"p" * 240 + b"\r\n") * 4
        heavy_suffix = b"\r\n" + (b"# " + b"s" * 240 + b"\r\n") * 4
        original = heavy_prefix + _ORIGINAL_BLOCK.replace("\n", "\r\n").encode("utf-8") + heavy_suffix
        self.target.write_bytes(original)
        expected = ["outside", "neutral", "inside"]

        def verify(candidate):
            return None if self._behavior(candidate) == expected else _PRIVATE_DIAGNOSTIC

        oversized_wrong = _WRONG_BLOCK + "\n    # " + ("w" * 900)
        client = _ScriptedClient(_reply(oversized_wrong), _reply(_CORRECT_BLOCK))
        with patch("hivo.hybrid.local_repair.create_client", return_value=client):
            result = self._run(
                verify,
                start_line=5,
                end_line=8,
                num_ctx=512,
                max_tokens=112,
                context_lines=4,
                public_retry_feedback=lambda _: _PUBLIC_OBLIGATION,
            )

        self.assertEqual(result.status, "verified", result.error)
        self.assertNotIn("p" * 240, client.calls[0][0][-1]["content"])
        self.assertNotIn("w" * 900, client.calls[1][0][-1]["content"])
        self.assertNotIn("Rejected replacement from previous attempt", client.calls[1][0][-1]["content"])

        # When surrounding context fits but the rejected block alone overflows, keep surrounding context.
        self.target.write_bytes(self.original)
        compact_client = _ScriptedClient(_reply(oversized_wrong), _reply(_CORRECT_BLOCK))
        with patch("hivo.hybrid.local_repair.create_client", return_value=compact_client):
            compact_result = self._run(
                verify,
                num_ctx=700,
                max_tokens=100,
                context_lines=1,
                public_retry_feedback=lambda _: _PUBLIC_OBLIGATION,
            )

        self.assertEqual(compact_result.status, "verified", compact_result.error)
        self.assertIn("keep caf", compact_client.calls[0][0][-1]["content"])
        self.assertIn("keep caf", compact_client.calls[1][0][-1]["content"])
        self.assertNotIn("w" * 900, compact_client.calls[1][0][-1]["content"])
        self.assertNotIn("Rejected replacement from previous attempt", compact_client.calls[1][0][-1]["content"])
