"""Offline functional checks for clarification and worker cancellation boundaries."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hivo.hybrid import HybridAgentRunner, HybridRunConfig
from hivo.hybrid.local import run_local_task
from hivo.providers import ModelResponse, groq_orchestrator, ollama_worker
from hivo.tools import HookRegistry, ToolProfile


def _reply(*calls, content=""):
    return ModelResponse(
        content=content,
        finish_reason="tool_calls" if calls else "stop",
        tool_calls=tuple(
            {"id": call_id, "function": {"name": name, "arguments": arguments}}
            for call_id, name, arguments in calls
        ),
    )


class _ScriptedClient:
    def __init__(self, *steps):
        self.steps = iter(steps)
        self.messages = []

    def chat(self, messages, **_):
        self.messages.append(messages)
        step = next(self.steps)
        return step(messages) if callable(step) else step


class HybridInterruptionBoundaries(unittest.TestCase):
    def setUp(self):
        fixture = self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd(), prefix=".hybrid-boundary-"))
        self.workspace = Path(fixture).resolve()

    def _runner(self, orchestrator, worker, *, auto_checkpoint=True, worker_profile=None, **kwargs):
        return HybridAgentRunner(
            self.workspace,
            HybridRunConfig(
                orchestrator=groq_orchestrator(),
                worker=ollama_worker(),
                worker_profile=worker_profile,
                auto_checkpoint_worker=auto_checkpoint,
                include_run_command=False,
            ),
            orchestrator_client=orchestrator,
            worker_client=worker,
            **kwargs,
        )

    def test_bad_clarification_cannot_authorize_later_dispatch(self):
        def disconnected(*_):
            raise RuntimeError("Scripted failure of the user callback")

        dispatch = ("dependent", "dispatch_worker", {"task": "Write the choice", "target_files": ["out.txt"]})
        question = {"question": "Which label?", "options": ["red", "blue"]}
        for arguments, prompter, expected in (
            (question, disconnected, "clarification_required"),
            (question, lambda *_: {"text": "red"}, "clarification_required"),
            (question, lambda *_: "", "clarification_required"),
            (question, None, "clarification_required"),
            ({"question": " \t"}, lambda *_: "red", "clarification_failed"),
            ('{"question":', lambda *_: "red", "clarification_failed"),
        ):
            with self.subTest(arguments=arguments, prompter=prompter):
                target = self.workspace / "out.txt"
                target.unlink(missing_ok=True)
                orchestrator = _ScriptedClient(
                    _reply(dispatch, ("question", "ask_user", arguments)), _reply(dispatch), _reply(content="Done")
                )
                worker = _ScriptedClient(
                    _reply(("write", "write_file", {"path": "out.txt", "content": "guessed"})),
                    _reply(content="Wrote it"),
                )
                result = self._runner(orchestrator, worker, user_prompter=prompter).run("Write my chosen label")

                self.assertEqual(result.termination_reason, expected)
                self.assertEqual(result.error_code, expected.upper())
                self.assertEqual(result.orchestrator_tool_calls, 2)
                self.assertEqual(len(orchestrator.messages), 1)
                self.assertEqual(worker.messages, [])
                self.assertFalse(target.exists())
                self.assertEqual(result.verification_status, "not_checked")
                if expected == "clarification_required":
                    self.assertEqual(result.status, "clarification_required")
                    self.assertEqual(result.pending_clarification["question"], "Which label?")
                    self.assertEqual(result.pending_clarification["options"], ["red", "blue"])
                else:
                    self.assertEqual(result.status, "failed")
                    self.assertIsNone(result.pending_clarification)

    def test_observed_answer_preserves_native_receipts_and_unrelated_check(self):
        (self.workspace / "instructions.txt").write_bytes(b"fixture instructions")
        target = self.workspace / "out.txt"
        worker = _ScriptedClient(
            _reply(("write", "write_file", {"path": "out.txt", "content": "green"})),
            _reply(content="Wrote the chosen label"),
        )

        def after_answer(messages):
            self.assertEqual(worker.messages, [])
            self.assertFalse(target.exists())
            self.assertEqual([msg["tool_call_id"] for msg in messages[-2:]], ["stale", "question"])
            self.assertIn("CLARIFICATION_NOT_OBSERVED", messages[-2]["content"])
            self.assertIn('"answer": "green"', messages[-1]["content"])
            return _reply(
                ("check", "read_file", {"path": "instructions.txt"}),
                ("fresh", "dispatch_worker", {"task": "Write green", "target_files": ["out.txt"]}),
            )

        def after_dispatch(messages):
            self.assertEqual([msg["tool_call_id"] for msg in messages[-2:]], ["check", "fresh"])
            self.assertIn("fixture instructions", messages[-2]["content"])
            self.assertEqual(target.read_bytes(), b"green")
            return _reply(content="Done")

        orchestrator = _ScriptedClient(
            _reply(
                ("stale", "dispatch_worker", {"task": "Guess the label", "target_files": ["out.txt"]}),
                ("question", "ask_user", {"question": "Which label?", "options": ["red", "blue"]}),
            ),
            after_answer,
            after_dispatch,
        )
        result = self._runner(orchestrator, worker, user_prompter=lambda *_: "green").run("Write my chosen label")
        self.assertEqual(result.status, "completed")
        self.assertIsNone(result.pending_clarification)

    def test_cancel_after_scoped_writes_and_delete_restores_exact_bytes(self):
        target = self.workspace / "existing.txt"
        created = self.workspace / "new.txt"
        deleted = self.workspace / "removed.txt"
        original = "café\r\n  \r\n".encode("utf-8")
        deleted_bytes = b"\x00pre-existing\r\n"

        for interrupt in (True, False):
            with self.subTest(interrupt=interrupt):
                target.write_bytes(original)
                deleted.write_bytes(deleted_bytes)
                created.unlink(missing_ok=True)
                orchestrator = _ScriptedClient(
                    _reply(("dispatch", "dispatch_worker", {
                        "task": "Update scoped files", "target_files": [target.name, created.name, deleted.name],
                        "allow_delete": True,
                    })),
                    _reply(content="Done"),
                )

                def after_writes(_):
                    self.assertEqual(target.read_bytes(), b"candidate\r\n")
                    self.assertEqual(created.read_bytes(), b"")
                    self.assertFalse(deleted.exists())
                    if interrupt:
                        raise KeyboardInterrupt
                    return _reply(content="Wrote scoped files")

                worker = _ScriptedClient(
                    _reply(
                        ("replace", "write_file", {"path": target.name, "content": "candidate\n", "overwrite": True}),
                        ("create", "write_file", {"path": created.name, "content": ""}),
                        ("delete", "delete_file", {"path": deleted.name}),
                    ),
                    after_writes,
                )
                result = self._runner(
                    orchestrator, worker, auto_checkpoint=False, worker_profile=ToolProfile(max_active_tools=4),
                ).run("Update scoped files")
                report, = result.worker_runs
                if interrupt:
                    self.assertEqual((result.status, report.status), ("cancelled", "cancelled"))
                    self.assertEqual((result.error_code, report.error_code), ("CANCELLED", "CANCELLED"))
                    self.assertTrue(report.rolled_back)
                    self.assertEqual(report.modified_files, ())
                    self.assertEqual(report.unified_diff, "")
                    self.assertEqual(target.read_bytes(), original)
                    self.assertFalse(created.exists())
                    self.assertEqual(deleted.read_bytes(), deleted_bytes)
                else:
                    self.assertEqual((result.status, report.status), ("completed", "done"))
                    self.assertFalse(report.rolled_back)
                    self.assertEqual(target.read_bytes(), b"candidate\r\n")
                    self.assertEqual(created.read_bytes(), b"")
                    self.assertFalse(deleted.exists())
                self.assertEqual(len(orchestrator.messages), 1 if interrupt else 2)
                self.assertEqual(len(worker.messages), 2)

    def test_cancel_before_write_receipt_restores_only_attributable_outputs(self):
        existing = self.workspace / "existing.txt"
        pending = self.workspace / "pending.txt"
        untouched = self.workspace / "untouched.txt"
        for host_overwrites in (False, True):
            with self.subTest(host_overwrites=host_overwrites):
                existing.write_bytes(b"original")
                pending.unlink(missing_ok=True)
                untouched.write_bytes(b"also original")
                hooks = HookRegistry()

                @hooks.on_post_edit
                def interrupt_before_receipt(_, relative, path, _context):
                    if relative != pending.name:
                        return []
                    self.assertEqual(path.read_bytes(), b"worker output")
                    untouched.write_bytes(b"unrelated host edit")
                    if host_overwrites:
                        path.write_bytes(b"host replacement")
                    raise KeyboardInterrupt

                orchestrator = _ScriptedClient(_reply(("dispatch", "dispatch_worker", {
                    "task": "Make two edits", "target_files": [existing.name, pending.name, untouched.name],
                })))
                worker = _ScriptedClient(_reply(
                    ("replace", "write_file", {"path": existing.name, "content": "candidate", "overwrite": True}),
                    ("create", "write_file", {"path": pending.name, "content": "worker output"}),
                ))
                result = self._runner(orchestrator, worker, hooks=hooks).run("Make two edits")
                report, = result.worker_runs
                code = "ROLLBACK_FAILED" if host_overwrites else "CANCELLED"
                self.assertEqual((result.error_code, report.error_code), (code, code))
                self.assertEqual(report.rolled_back, not host_overwrites)
                self.assertEqual(existing.read_bytes(), b"original")
                self.assertEqual(untouched.read_bytes(), b"unrelated host edit")
                if host_overwrites:
                    self.assertIsNotNone(report.rollback_error)
                    self.assertEqual(pending.read_bytes(), b"host replacement")
                else:
                    self.assertIsNone(report.rollback_error)
                    self.assertFalse(pending.exists())
                self.assertEqual(len(orchestrator.messages), 1)
                self.assertEqual(len(worker.messages), 1)

    def test_direct_local_cancellation_during_acceptance_rolls_back_draft(self):
        target = self.workspace / "out.py"
        worker = _ScriptedClient(_reply(content="```python\nVALUE = 1\n```"))

        def interrupted_check(candidate):
            self.assertEqual(candidate, b"VALUE = 1\n")
            self.assertEqual(target.read_bytes(), candidate)
            raise KeyboardInterrupt

        with patch("hivo.hybrid.local.create_client", return_value=worker):
            result = run_local_task(
                self.workspace, "Define VALUE", target_file=target.name, model="offline-fixture",
                check=interrupted_check,
            )
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.worker.error_code, "CANCELLED")
        self.assertTrue(result.worker.rolled_back)
        self.assertIsNone(result.artifact_sha256)
        self.assertFalse(target.exists())
        self.assertEqual(len(worker.messages), 1)
