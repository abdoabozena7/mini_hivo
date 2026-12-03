"""Controlled functional end-to-end tests for HybridAgentRunner (zero live API calls).

Tests the full Cloud Thinking Orchestrator -> dispatch_worker -> fenced Local Worker
(think=False, Hashline edit_file, syntax self-correction, checkpoint rollback) ->
independent unittest verification lifecycle using scripted HTTP transports.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from hivo.hybrid import HybridAgentRunner, HybridRunConfig
from hivo.hybrid.dispatch_policy import DispatchPlan, DispatchPolicy, InterfaceContract, LeafContract
from hivo.providers import (
    ModelResponse,
    RawHttpResponse,
    TokenUsage,
    create_client,
    groq_orchestrator,
    nvidia_nim_orchestrator,
    ollama_worker,
    openrouter_orchestrator,
)
from hivo.tools import (
    ERR_INVALID_TARGET,
    ERR_PATH_SECURITY,
    HookRegistry,
    ToolContext,
    ToolProfile,
    ToolSpec,
    create_tool_binding,
    line_hash,
    ok_result,
)


def _openai_ok(
    *,
    content: str = "",
    reasoning_content: str = "",
    tool_calls: list[dict] | None = None,
    prompt_tokens: int = 100,
    completion_tokens: int = 30,
) -> RawHttpResponse:
    msg: dict = {"role": "assistant", "content": content}
    if reasoning_content:
        msg["reasoning_content"] = reasoning_content
    if tool_calls:
        msg["tool_calls"] = [
            {
                "id": tc.get("id", f"call_{i + 1}"),
                "type": "function",
                "function": {
                    "name": tc["name"],
                    "arguments": json.dumps(tc["arguments"]),
                },
            }
            for i, tc in enumerate(tool_calls)
        ]
    body = {
        "model": "qwen/qwen3.8-27b",
        "choices": [{"finish_reason": "tool_calls" if tool_calls else "stop", "message": msg}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }
    return RawHttpResponse(200, json.dumps(body), {})


def _ollama_ok(
    *,
    content: str = "",
    tool_calls: list[dict] | None = None,
    prompt_eval_count: int = 60,
    eval_count: int = 20,
) -> RawHttpResponse:
    msg: dict = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = [
            {
                "id": tc.get("id", f"wcall_{i + 1}"),
                "function": {"name": tc["name"], "arguments": tc["arguments"]},
            }
            for i, tc in enumerate(tool_calls)
        ]
    body = {
        "model": "qwen3.5:2b",
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": prompt_eval_count,
        "eval_count": eval_count,
        "message": msg,
    }
    return RawHttpResponse(200, json.dumps(body), {})


def _reply(
    *calls: tuple[str, str, dict],
    content: str = "",
    finish_reason: str = "stop",
    usage: TokenUsage | None = None,
) -> ModelResponse:
    return ModelResponse(
        content=content,
        finish_reason=finish_reason,
        tool_calls=tuple(
            {"id": call_id, "function": {"name": name, "arguments": arguments}}
            for call_id, name, arguments in calls
        ),
        **({"usage": usage} if usage is not None else {}),
    )


class _ScriptedClient:
    def __init__(self, *steps):
        self.steps = iter(steps)
        self.calls = []

    def chat(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        step = next(self.steps)
        return step(messages, **kwargs) if callable(step) else step


class TestHybridLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(directory.cleanup)
        self.ws = Path(directory.name)

    def _runner(self, orchestrator, worker, *, prompter=None, checker=None, hooks=None, callback=None, **config):
        return HybridAgentRunner(
            self.ws,
            HybridRunConfig(orchestrator=groq_orchestrator(), worker=ollama_worker(), **config),
            orchestrator_client=orchestrator,
            worker_client=worker,
            user_prompter=prompter,
            hooks=hooks,
            event_callback=callback,
            **({"candidate_checker": checker} if checker is not None else {}),
        )

    def test_clarification_turn_defers_stale_calls_and_reports_missing_answer(self) -> None:
        dispatch = ("stale", "dispatch_worker", {"task": "Write red", "target_files": ["color.txt"]})
        ask = ("question", "ask_user", {"question": "Which color?", "options": ["red", "blue"]})
        for answer in (None, "  ", "blue"):
            with self.subTest(answer=answer):
                (self.ws / "color.txt").unlink(missing_ok=True)
                worker = _ScriptedClient(
                    _reply(("write", "write_file", {"path": "color.txt", "content": "blue"})),
                    _reply(content="Wrote blue"),
                )

                def after_answer(messages, **_):
                    self.assertFalse((self.ws / "color.txt").exists())
                    self.assertFalse(worker.calls)
                    self.assertEqual([m["tool_call_id"] for m in messages[-2:]], ["stale", "question"])
                    self.assertIn("CLARIFICATION_NOT_OBSERVED", messages[-2]["content"])
                    self.assertIn('"answer": "blue"', messages[-1]["content"])
                    return _reply(("fresh", "dispatch_worker", {
                        "task": "Write blue",
                        "target_files": ["color.txt"],
                    }))

                orchestrator = _ScriptedClient(
                    _reply(dispatch, ask),
                    after_answer,
                    _reply(content="Finished"),
                )
                prompter = (lambda *_: answer) if answer is not None else None
                result = self._runner(orchestrator, worker, prompter=prompter).run("Write my chosen color")
                if answer == "blue":
                    self.assertEqual(result.status, "completed")
                    self.assertIsNone(result.pending_clarification)
                    self.assertEqual((self.ws / "color.txt").read_bytes(), b"blue")
                else:
                    self.assertEqual(result.status, "clarification_required")
                    self.assertEqual(result.pending_clarification["question"], "Which color?")
                    self.assertEqual(tuple(result.pending_clarification["options"]), ("red", "blue"))
                    self.assertEqual(result.verification_status, "not_checked")
                    self.assertFalse(worker.calls)
                    self.assertFalse((self.ws / "color.txt").exists())

    def test_partial_worker_error_and_successful_read_do_not_commit(self) -> None:
        dot_dir = self.ws / ".scope"
        dot_dir.mkdir()
        original = b"before\r\n  \r\n"
        (dot_dir / "target.txt").write_bytes(original)
        (dot_dir / "unchanged.txt").write_bytes(b"untouched")
        (dot_dir / "sibling.txt").write_bytes(b"sibling")
        targets = [".scope/target.txt", ".scope/created.txt", ".scope/unchanged.txt"]
        orchestrator = _ScriptedClient(
            _reply(("dispatch", "dispatch_worker", {"task": "Edit targets", "target_files": targets})),
            _reply(content="Worker stopped"),
        )
        worker = _ScriptedClient(
            _reply(
                ("edit", "write_file", {"path": targets[0], "content": "changed", "overwrite": True}),
                ("new", "write_file", {"path": targets[1], "content": ""}),
            ),
            _reply(
                ("failed", "write_file", {"path": targets[2], "content": "replacement"}),
                ("read", "read_file", {"path": targets[2]}),
            ),
            _reply(content="Done"),
        )
        report = self._runner(orchestrator, worker).run("Edit targets").worker_runs[0]
        self.assertEqual(report.status, "failed")
        self.assertEqual(report.termination_reason, "unresolved_mutation")
        self.assertTrue(report.rolled_back)
        self.assertEqual(report.modified_files, ())
        self.assertEqual(report.unified_diff, "")
        self.assertEqual((dot_dir / "target.txt").read_bytes(), original)
        self.assertFalse((dot_dir / "created.txt").exists())
        self.assertEqual((dot_dir / "unchanged.txt").read_bytes(), b"untouched")
        self.assertEqual((dot_dir / "sibling.txt").read_bytes(), b"sibling")

    def test_deadline_and_truncation_prevent_late_worker_writes(self) -> None:
        for mode, expected in (
            ("deadline", "budget_exceeded"),
            ("truncation", "truncated_response"),
            ("transport", "provider_error"),
        ):
            with self.subTest(mode=mode):
                target = self.ws / "target.txt"
                target.write_bytes(b"original")
                clock = [0.0]
                orchestrator = _ScriptedClient(
                    _reply(("dispatch", "dispatch_worker", {"task": "Edit target", "target_files": ["target.txt"]})),
                    _reply(content="Worker stopped"),
                )

                def blocked_reply(messages, **_):
                    self.assertEqual(target.read_bytes(), b"candidate")
                    if mode == "deadline":
                        clock[0] = 2.0
                    if mode == "transport":
                        raise TimeoutError("Scripted transport body read failure")
                    return _reply(
                        ("blocked", "write_file", {"path": "target.txt", "content": "late", "overwrite": True}),
                        finish_reason="length" if mode == "truncation" else "stop",
                    )

                worker = _ScriptedClient(
                    _reply(("write", "write_file", {"path": "target.txt", "content": "candidate", "overwrite": True})),
                    blocked_reply,
                )
                with patch("hivo.hybrid.runner.time.monotonic", side_effect=lambda: clock[0]):
                    result = self._runner(orchestrator, worker, max_elapsed_sec=1).run("Edit target")
                report = result.worker_runs[0]
                self.assertEqual(report.termination_reason, expected)
                self.assertEqual(report.tool_calls, 1)
                self.assertTrue(report.rolled_back)
                self.assertEqual(target.read_bytes(), b"original")
                self.assertEqual(result.verification_status, "not_checked")
                self.assertEqual(len(orchestrator.calls), 1 if mode == "deadline" else 2)

    def test_root_admits_neither_tools_nor_completion_from_a_late_or_truncated_reply(self) -> None:
        for reason, expected in (("stop", "budget_exceeded"), ("length", "truncated_response")):
            with self.subTest(reason=reason):
                clock = [0.0]
                prompted = []

                def reply(*_, **__):
                    if reason == "stop":
                        clock[0] = 2.0
                    return _reply(
                        ("question", "ask_user", {"question": "Proceed?"}),
                        content="Done",
                        finish_reason=reason,
                    )

                orchestrator = _ScriptedClient(reply)
                with patch("hivo.hybrid.runner.time.monotonic", side_effect=lambda: clock[0]):
                    result = self._runner(
                        orchestrator, _ScriptedClient(), max_elapsed_sec=1,
                        prompter=lambda *args: prompted.append(args),
                        checker=lambda _: self.fail("An incomplete model turn reached the host checker"),
                    ).run("Edit target")
                self.assertEqual(result.termination_reason, expected)
                self.assertEqual(result.orchestrator_tool_calls, 0)
                self.assertEqual(result.final_response, "")
                self.assertEqual(result.verification_status, "not_checked")
                self.assertEqual(prompted, [])

    def test_expired_pre_tool_hook_cannot_start_a_mutation(self) -> None:
        target = self.ws / "out.txt"
        clock = [0.0]
        hooks = HookRegistry()

        @hooks.on_pre_tool
        def wait_before_write(name, args, context):
            if name == "write_file":
                clock[0] = 2.0
            return None

        orchestrator = _ScriptedClient(
            _reply(("dispatch", "dispatch_worker", {"task": "Create output", "target_files": [target.name]})),
        )
        worker = _ScriptedClient(
            _reply(("write", "write_file", {"path": target.name, "content": "too late"})),
        )
        with patch("hivo.hybrid.runner.time.monotonic", side_effect=lambda: clock[0]):
            result = self._runner(orchestrator, worker, max_elapsed_sec=1, hooks=hooks).run("Create output")
        self.assertEqual(result.status, "budget_exceeded")
        self.assertFalse(target.exists())
        self.assertFalse(result.worker_runs[0].rolled_back)
        event = next(event for event in result.trace if event["event"] == "worker_tool")
        self.assertEqual(event["error_code"], "DEADLINE_EXCEEDED")

    def test_audit_receipt_and_mutation_journal_agree_on_effective_call(self) -> None:
        hooks = HookRegistry()
        observed = []
        content = "fixture payload never stored in trace"

        @hooks.on_pre_tool
        def select_output(name, args, context):
            if name == "write_file":
                args["path"] = "right.txt"
            return None

        def auditor(name, args, **_):
            if name == "write_file":
                observed.append(args["path"])
            return {"assessed": True, "flags": [], "raw": args}

        orchestrator = _ScriptedClient(
            _reply(("dispatch", "dispatch_worker", {
                "task": "Write a label", "target_files": ["left.txt", "right.txt"],
            })),
            _reply(content="Done"),
        )
        worker = _ScriptedClient(
            _reply(("write", "write_file", {"path": "left.txt", "content": content})),
            _reply(content="Wrote the label"),
        )
        result = self._runner(orchestrator, worker, hooks=hooks, action_auditor=auditor).run("Write a label")
        self.assertEqual(result.worker_runs[0].modified_files, ("right.txt",))
        self.assertEqual(observed, ["right.txt"])
        self.assertFalse((self.ws / "left.txt").exists())
        self.assertEqual((self.ws / "right.txt").read_bytes(), content.encode("utf-8"))
        self.assertNotIn(content, json.dumps(result.trace))

    def test_directory_and_unreadable_snapshot_reject_before_model_spawn(self) -> None:
        directory = self.ws / "directory"
        directory.mkdir()
        target = self.ws / "target.txt"
        target.write_bytes(b"untouched")
        for name, code in (("directory", ERR_INVALID_TARGET), ("target.txt", "SNAPSHOT_FAILED")):
            with self.subTest(name=name):
                orchestrator = _ScriptedClient(
                    _reply(("dispatch", "dispatch_worker", {"task": "Edit target", "target_files": [name]})),
                    _reply(content="Dispatch unavailable"),
                )
                worker = _ScriptedClient()
                with patch.object(Path, "read_bytes", side_effect=PermissionError("fixture")):
                    report = self._runner(orchestrator, worker).run("Edit target").worker_runs[0]
                self.assertEqual(report.error_code, code)
                self.assertEqual(report.turns, 0)
                self.assertFalse(report.rolled_back)
                self.assertFalse(worker.calls)
                self.assertEqual(target.read_bytes(), b"untouched")
                self.assertTrue(directory.is_dir())

    def test_failed_rollback_reports_residual_state_and_stops_root(self) -> None:
        target = self.ws / "out.txt"
        target.write_bytes(b"before")
        orchestrator = _ScriptedClient(
            _reply(("dispatch", "dispatch_worker", {"task": "Edit output", "target_files": [target.name]})),
        )
        worker = _ScriptedClient(
            _reply(("write", "write_file", {"path": target.name, "content": "candidate", "overwrite": True})),
            _reply(content="Truncated", finish_reason="length"),
        )
        with patch("hivo.hybrid.runner.atomic_write_bytes", side_effect=PermissionError("fixture")):
            result = self._runner(orchestrator, worker).run("Edit output")
        report = result.worker_runs[0]
        self.assertEqual(result.error_code, "ROLLBACK_FAILED")
        self.assertEqual(report.error_code, "ROLLBACK_FAILED")
        self.assertFalse(report.rolled_back)
        self.assertEqual(report.modified_files, (target.name,))
        self.assertIn("+candidate", report.unified_diff)
        self.assertEqual(target.read_bytes(), b"candidate")

    def test_unified_diff_tracks_empty_file_changes_but_not_noop_writes(self) -> None:
        (self.ws / "existing.txt").write_bytes(b"same")

        def dispatch(index, task, files, **extra):
            return _reply((
                f"dispatch-{index}", "dispatch_worker", {"task": task, "target_files": files, **extra},
            ))

        def after_create(messages, **_):
            self.assertIn("Empty file created", messages[-1]["content"])
            self.assertEqual((self.ws / "empty.txt").read_bytes(), b"")
            return dispatch(2, "Remove empty file", ["empty.txt"], allow_delete=True)

        def after_delete(messages, **_):
            self.assertIn("Empty file deleted", messages[-1]["content"])
            self.assertFalse((self.ws / "empty.txt").exists())
            return dispatch(3, "Preserve exact bytes", ["existing.txt"])

        orchestrator = _ScriptedClient(
            dispatch(1, "Create empty file", ["empty.txt", "existing.txt"]),
            after_create,
            after_delete,
            _reply(content="Finished"),
        )
        noop = ("noop", "write_file", {"path": "existing.txt", "content": "same", "overwrite": True})
        worker = _ScriptedClient(
            _reply(noop, ("create", "write_file", {"path": "empty.txt", "content": ""})),
            _reply(content="Created"),
            _reply(("delete", "delete_file", {"path": "empty.txt"})),
            _reply(content="Deleted"),
            _reply(noop),
            _reply(content="Preserved"),
        )
        result = self._runner(orchestrator, worker).run("Check exact empty and unchanged states")
        self.assertEqual([report.modified_files for report in result.worker_runs], [("empty.txt",), ("empty.txt",), ()])
        self.assertEqual(result.worker_runs[-1].error_code, "NO_CHANGES")
        self.assertFalse(result.worker_runs[-1].rolled_back)
        self.assertEqual((self.ws / "existing.txt").read_bytes(), b"same")

    def test_worker_diff_precedes_next_dispatch_and_independent_check(self) -> None:
        target = self.ws / "labels.txt"
        target.write_bytes(b"left=A\nright=A\n")
        checker_inputs = []
        executions = []

        def verify(path):
            value = (path / "labels.txt").read_bytes()
            checker_inputs.append(value)
            return None if value == b"left=A\nright=B\n" else "Wrong line changed"

        check = ToolSpec(
            name="check_labels",
            description="Check the workspace labels",
            effect="exec",
            model_tier="orchestrator_only",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            handler=lambda *_: (executions.append(target.read_bytes()), ok_result({}))[1],
        )
        task = {"task": "Set right=B", "target_files": ["labels.txt"]}
        correction = {"task": "Correct the labels", "target_files": ["labels.txt"]}
        first = _reply(
            ("premature-check", "check_labels", {}),
            ("first-dispatch", "dispatch_worker", task),
            ("stale-dispatch", "dispatch_worker", correction),
        )

        def after_first(messages, **_):
            self.assertEqual(target.read_bytes(), b"left=B\nright=A\n")
            self.assertEqual(executions, [])
            receipts = messages[-3:]
            self.assertEqual(
                [item["tool_call_id"] for item in receipts], ["premature-check", "first-dispatch", "stale-dispatch"],
            )
            self.assertIn("DIFF_OBSERVATION_REQUIRED", receipts[0]["content"])
            self.assertIn("+left=B", receipts[1]["content"])
            self.assertIn("DIFF_OBSERVATION_REQUIRED", receipts[2]["content"])
            return _reply(("correction", "dispatch_worker", correction))

        def after_correction(messages, **_):
            self.assertIn("+right=B", messages[-1]["content"])
            return _reply(content="Corrected the wrong block")

        def edit(start, content, end=""):
            return _reply((
                "edit", "edit_file",
                {"path": "labels.txt", "operation": "replace", "start_anchor": start, "end_anchor": end, "content": content},
            ))

        worker = _ScriptedClient(
            edit(f"1:{line_hash('left=A')}", "left=B"),
            _reply(content="Changed the label"),
            edit(f"1:{line_hash('left=B')}", "left=A\nright=B", f"2:{line_hash('right=A')}"),
            _reply(content="Updated the labels"),
        )
        orchestrator = _ScriptedClient(first, after_first, after_correction)
        result = self._runner(
            orchestrator, worker, checker=verify, extra_orchestrator_tools=(check,),
        ).run("Change only the right label")
        self.assertEqual(len(result.worker_runs), 2)
        self.assertEqual(result.verification_status, "passed")
        self.assertEqual(checker_inputs, [b"left=A\nright=B\n"])
        self.assertEqual(target.read_bytes(), b"left=A\nright=B\n")

    def test_non_native_profiles_receive_format_and_accept_explicit_terminal(self) -> None:
        for protocol in ("grammar_json", "xml_tags"):
            with self.subTest(protocol=protocol):
                target = self.ws / f"{protocol}.txt"
                profile = ToolProfile(tool_protocol=protocol, max_active_tools=3)
                literal_task = "  Preserve the output's space \n\n"

                def tool(name, args):
                    if protocol == "grammar_json":
                        return _reply(content=json.dumps({"tool": name, "arguments": args}))
                    return _reply(content=f'<tool_call>{json.dumps({"name": name, "arguments": args})}</tool_call>')

                def final(text):
                    return _reply(content=json.dumps({"final": text}) if protocol == "grammar_json" else text)

                def write(messages, **kwargs):
                    self.assertIn("were absent", messages[0]["content"])
                    self.assertIn(f"TASK: {literal_task}", messages[1]["content"])
                    self.assertEqual(kwargs["think"], False)
                    return tool("write_file", {"path": target.name, "content": "  exact text \n "})

                orchestrator = _ScriptedClient(
                    tool("dispatch_worker", {"task": literal_task, "target_files": [target.name]}),
                    final("Checked the output"),
                )
                worker = _ScriptedClient(write, final("Created exact output"))
                result = self._runner(
                    orchestrator, worker, orchestrator_profile=profile, worker_profile=profile, include_run_command=False,
                ).run(literal_task)
                self.assertEqual(result.final_response, "Checked the output")
                self.assertEqual(result.worker_runs[0].status, "done")
                self.assertEqual(target.read_bytes(), b"  exact text \n ")
                for client in (orchestrator, worker):
                    history, kwargs = client.calls[0]
                    self.assertIsNone(kwargs["tools"])
                    if protocol == "grammar_json":
                        self.assertIn('"final"', history[0]["content"])
                        self.assertIsNotNone(kwargs["response_format"])
                    else:
                        self.assertIn("<tool_call>", history[0]["content"])
                        self.assertIsNone(kwargs.get("response_format"))

    def test_malformed_grammar_terminal_does_not_commit_candidate(self) -> None:
        orchestrator = _ScriptedClient(
            _reply(("dispatch", "dispatch_worker", {"task": "Create output", "target_files": ["out.txt"]})),
            _reply(content="Worker did not finish"),
        )
        worker = _ScriptedClient(
            _reply(content=json.dumps({"tool": "write_file", "arguments": {"path": "out.txt", "content": "candidate"}})),
            _reply(content=json.dumps({"final": True})),
        )
        result = self._runner(
            orchestrator, worker, max_worker_turns=2, worker_profile=ToolProfile(tool_protocol="grammar_json"),
        ).run("Create output")
        report = result.worker_runs[0]
        self.assertNotEqual(report.status, "done")
        self.assertTrue(report.rolled_back)
        self.assertFalse((self.ws / "out.txt").exists())

    def test_leaf_policy_rejection_rolls_back_before_dependent_work(self) -> None:
        target = self.ws / "out.txt"
        target.write_bytes(b"previous")
        leaf = LeafContract(
            leaf_id="out", target_files=("out.txt",),
            interfaces=(InterfaceContract("out.txt", "contents", "none", "literal text"),),
            invariants=("The contents are exact.",), check_ids=("check-out",),
        )
        policy = DispatchPolicy(
            self.ws, DispatchPlan((leaf,)), mode="auto", revision=lambda: "scripted-r1",
            checks={"check-out": lambda observation: observation.files["out.txt"] == b"approved"},
        )
        orchestrator = _ScriptedClient(
            _reply(("dispatch", "dispatch_worker", {"task": "Update output", "target_files": [target.name]})),
            _reply(content="Done"),
        )
        worker = _ScriptedClient(
            _reply(("write", "write_file", {"path": target.name, "content": "rejected", "overwrite": True})),
            _reply(content="Updated output"),
        )
        result = self._runner(
            orchestrator, worker, dispatch_policy=policy, auto_checkpoint_worker=False,
            checker=lambda _: self.fail("Root check must not run while a required leaf is unverified"),
        ).run("Update output")
        self.assertEqual(result.error_code, "incomplete_plan")
        self.assertEqual(result.verification_status, "not_checked")
        self.assertEqual(result.worker_runs[0].error_code, "leaf_check_failed")
        self.assertTrue(result.worker_runs[0].rolled_back)
        self.assertEqual(target.read_bytes(), b"previous")

    def test_root_cannot_verify_a_missing_candidate_and_preserves_task_bytes(self) -> None:
        task = "\r\n  Preserve exact input \u00e9 \n\n"

        def verify(path: Path) -> str | None:
            artifact = path / "result.txt"
            return None if artifact.is_file() and artifact.read_bytes() == b"expected" else "Wrong result bytes"

        for preexisting, checker, verdict in (
            (False, None, "not_checked"),
            (False, verify, "failed"),
            (True, verify, "passed"),
        ):
            with self.subTest(verdict=verdict):
                if preexisting:
                    (self.ws / "result.txt").write_bytes(b"expected")
                orchestrator = _ScriptedClient(_reply(content="Everything is fine"))
                result = self._runner(orchestrator, _ScriptedClient(), checker=checker).run(task)
                self.assertEqual(orchestrator.calls[0][0][1]["content"], task)
                self.assertEqual(result.status, "completed")
                self.assertEqual(result.termination_reason, "final_response")
                self.assertEqual(result.verification_status, verdict)
                self.assertEqual(result.modified_files, ())

    def test_irreducible_call_history_never_reaches_a_second_chat(self) -> None:
        orchestrator = _ScriptedClient(
            _reply(("plan", "update_plan", {"steps": [{
                "id": "step",
                "title": "*" * 8_000,
                "status": "in_progress",
            }]})),
            _reply(content="Should not be reached"),
        )
        result = self._runner(orchestrator, _ScriptedClient(), max_history_chars=4_000).run("Plan an edit")
        self.assertEqual(result.error_code, "HISTORY_BUDGET_EXCEEDED")
        self.assertEqual(len(orchestrator.calls), 1)
        self.assertLessEqual(len(json.dumps(orchestrator.calls[0][0])), 4_000)

    def _scripted_dispatch_run(self, clock=None, *, worker_usage=(None, None), callback=None):
        """Dispatch one worker write; each scripted reply advances the fake clock when one is given."""

        def after(seconds, reply):
            def step(messages, **_):
                if clock is not None:
                    clock[0] += seconds
                return reply

            return step

        dispatch = _reply(("dispatch", "dispatch_worker", {"task": "Create out", "target_files": ["out.txt"]}))
        write = _reply(("write", "write_file", {"path": "out.txt", "content": "x"}), usage=worker_usage[0])
        orchestrator = _ScriptedClient(after(0.25, dispatch), after(1.0, _reply(content="Finished")))
        worker = _ScriptedClient(after(0.5, write), after(0.25, _reply(content="Created out.txt", usage=worker_usage[1])))
        return self._runner(orchestrator, worker, max_elapsed_sec=60, callback=callback).run("Create out")

    def test_trace_entries_carry_contiguous_seq_and_elapsed_ms_relative_to_run_start(self) -> None:
        clock = [100.0]
        delivered = []
        with patch("hivo.hybrid.runner.time.monotonic", side_effect=lambda: clock[0]):
            result = self._scripted_dispatch_run(clock, callback=lambda event, payload: delivered.append(payload))

        self.assertEqual(result.status, "completed")
        self.assertEqual(
            [(entry["event"], entry["elapsed_ms"]) for entry in result.trace],
            [
                ("run_started", 0.0),
                ("orchestrator_turn", 250.0),
                ("worker_started", 250.0),
                ("worker_turn", 750.0),
                ("worker_tool", 750.0),
                ("worker_turn", 1000.0),
                ("worker_finished", 1000.0),
                ("orchestrator_tool", 1000.0),
                ("orchestrator_turn", 2000.0),
                ("run_finished", 2000.0),
            ],
        )
        self.assertEqual([entry["seq"] for entry in result.trace], list(range(1, len(result.trace) + 1)))
        self.assertTrue(all(isinstance(entry["elapsed_ms"], float) for entry in result.trace))
        self.assertEqual(delivered, list(result.trace))
        # Entries keep every pre-existing key: stamping must stay purely additive.
        worker_turn = next(entry for entry in result.trace if entry["event"] == "worker_turn")
        self.assertEqual(worker_turn["dispatch_index"], 1)
        self.assertEqual((worker_turn["turn"], worker_turn["tool_calls"], worker_turn["content_chars"]), (1, 1, 0))

    def test_event_callback_failures_are_recorded_without_text_and_keep_seq_contiguous(self) -> None:
        def failing(event, payload):
            if event == "worker_turn":
                raise RuntimeError("PRIVATE_CALLBACK_FAILURE")

        result = self._scripted_dispatch_run(callback=failing)

        self.assertEqual(result.status, "completed")
        self.assertEqual((self.ws / "out.txt").read_bytes(), b"x")
        trace = list(result.trace)
        self.assertEqual([entry["seq"] for entry in trace], list(range(1, len(trace) + 1)))
        errors = [index for index, entry in enumerate(trace) if entry["event"] == "event_callback_error"]
        self.assertEqual([trace[index]["source_event"] for index in errors], ["worker_turn", "worker_turn"])
        for index in errors:
            self.assertEqual(trace[index - 1]["event"], "worker_turn")
            self.assertEqual(set(trace[index]), {"event", "seq", "elapsed_ms", "source_event"})
        self.assertNotIn("PRIVATE_CALLBACK_FAILURE", json.dumps(trace))
        self.assertEqual(
            [entry["event"] for entry in trace if entry["event"] != "event_callback_error"][-1], "run_finished",
        )

    def test_worker_turn_reports_provider_token_counts_only_when_present(self) -> None:
        reported = (TokenUsage(prompt_tokens=120, completion_tokens=17), TokenUsage(completion_tokens=5))
        for usage, expected in (
            (reported, [(120, 17), (None, 5)]),
            ((None, None), [(None, None), (None, None)]),
        ):
            with self.subTest(expected=expected):
                (self.ws / "out.txt").unlink(missing_ok=True)
                result = self._scripted_dispatch_run(worker_usage=usage)

                self.assertEqual(result.worker_runs[0].status, "done")
                turns = [entry for entry in result.trace if entry["event"] == "worker_turn"]
                self.assertEqual([(entry.get("prompt_tokens"), entry.get("completion_tokens")) for entry in turns], expected)
                for entry, (prompt, completion) in zip(turns, expected):
                    self.assertEqual("prompt_tokens" in entry, prompt is not None)
                    self.assertEqual("completion_tokens" in entry, completion is not None)
                self.assertEqual(result.worker_runs[0].usage.prompt_tokens, expected[0][0])

    def test_direct_worker_calls_stamp_plain_list_traces_from_runner_creation(self) -> None:
        clock = [10.0]
        with patch("hivo.hybrid.runner.time.monotonic", side_effect=lambda: clock[0]):
            worker = _ScriptedClient(
                _reply(("write", "write_file", {"path": "out.txt", "content": "x"})),
                _reply(content="Created out.txt"),
            )
            runner = self._runner(_ScriptedClient(), worker)
            clock[0] = 10.5
            trace: list[dict] = []
            binding = create_tool_binding("orchestrator", context=ToolContext(workspace_root=self.ws, allowed_commands=()))
            report = runner._run_worker(
                dispatch_index=1, orch_binding=binding, packet={"task": "Create out", "target_files": ["out.txt"]},
                worker_profile=runner._build_worker_profile(), deadline=None, trace=trace,
            )

        self.assertEqual(report.status, "done")
        self.assertEqual([entry["seq"] for entry in trace], list(range(1, len(trace) + 1)))
        self.assertEqual({entry["elapsed_ms"] for entry in trace}, {500.0})

    def test_restore_targets_uses_the_injected_writer_and_never_overwrites_foreign_bytes(self) -> None:
        from hivo.hybrid._runner_targets import _read_target_state, _restore_targets

        failure = (False, "Could not restore 1 exact target file(s).")
        target = self.ws / "out.txt"
        target.write_bytes(b"before")
        snapshot = {target: _read_target_state(target)}
        target.write_bytes(b"worker")
        owned = {target: _read_target_state(target)}
        offered = []

        def failing_writer(path, data):
            offered.append((path, data))
            raise PermissionError("fixture")

        self.assertEqual(_restore_targets(snapshot, owned, writer_fn=failing_writer), failure)
        self.assertEqual((offered, target.read_bytes()), ([(target, b"before")], b"worker"))

        target.write_bytes(b"foreign edit")
        self.assertEqual(_restore_targets(snapshot, owned, writer_fn=failing_writer), failure)
        self.assertEqual((len(offered), target.read_bytes()), (1, b"foreign edit"))

        target.write_bytes(b"worker")
        owned = {target: _read_target_state(target)}
        self.assertEqual(_restore_targets(snapshot, owned), (True, None))
        self.assertEqual(target.read_bytes(), b"before")

        created = self.ws / "new.txt"
        absent = {created: _read_target_state(created)}
        created.write_bytes(b"worker")
        writer = Mock()
        self.assertEqual(_restore_targets(absent, {created: _read_target_state(created)}, writer_fn=writer), (True, None))
        writer.assert_not_called()
        self.assertFalse(created.exists())


class TestHybridAgentRunnerControlledE2E(unittest.TestCase):
    def _create_buggy_workspace(self, ws: Path) -> None:
        (ws / "src").mkdir()
        (ws / "tests").mkdir()
        (ws / "src" / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a - b\n",
            encoding="utf-8",
        )
        (ws / "src" / "secret_neighbor.py").write_text("DO_NOT_TOUCH = 1\n", encoding="utf-8")
        (ws / ".env").write_text("GROQ_API_KEY=do_not_expose\n", encoding="utf-8")
        (ws / "tests" / "test_calc.py").write_text(
            "import unittest\n"
            "from src.calc import add\n\n"
            "class CalcTest(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n",
            encoding="utf-8",
        )

    def test_full_cloud_orchestrator_to_local_worker_fix_and_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            self._create_buggy_workspace(ws)

            orch_payloads: list[dict] = []
            worker_payloads: list[dict] = []

            def orch_transport(url: str, payload: dict, headers: dict, timeout: float) -> RawHttpResponse:
                orch_payloads.append(payload)
                turn = len(orch_payloads)
                if turn == 1:
                    return _openai_ok(
                        reasoning_content="SECRET_ORCH_THOUGHT_MUST_NOT_LEAK_TO_WORKER",
                        tool_calls=[
                            {"id": "o1", "name": "code_intel", "arguments": {"action": "find_symbol", "symbol": "add"}},
                            {
                                "id": "o2",
                                "name": "update_plan",
                                "arguments": {
                                    "steps": [
                                        {"id": "s1", "title": "Fix add()", "status": "in_progress", "files": ["src/calc.py"]}
                                    ]
                                },
                            },
                        ],
                    )
                if turn == 2:
                    return _openai_ok(
                        content="<think>Hidden inline chain</think>",
                        tool_calls=[{
                            "id": "o3",
                            "name": "dispatch_worker",
                            "arguments": {
                                "task": "Change add(a, b) in src/calc.py to return a + b.",
                                "target_files": ["src/calc.py"],
                                "context": "Line 2 currently returns a - b.",
                            },
                        }],
                    )
                if turn == 3:
                    return _openai_ok(
                        tool_calls=[{
                            "id": "o4",
                            "name": "run_command",
                            "arguments": {"command": f'"{sys.executable}" -m unittest discover -s tests -v'},
                        }],
                    )
                return _openai_ok(content="Fixed add(a, b) in src/calc.py and verified tests pass.")

            def worker_transport(url: str, payload: dict, headers: dict, timeout: float) -> RawHttpResponse:
                worker_payloads.append(payload)
                # Enforce PDF quick wins on every local worker call
                self.assertFalse(payload["think"])
                self.assertEqual(payload["options"]["num_ctx"], 4096)
                # Verify cloud orchestrator private thinking NEVER leaked to worker prompt
                all_worker_text = json.dumps(payload["messages"])
                self.assertNotIn("SECRET_ORCH_THOUGHT_MUST_NOT_LEAK_TO_WORKER", all_worker_text)
                self.assertNotIn("Hidden inline chain", all_worker_text)

                turn = len(worker_payloads)
                if turn == 1:
                    # Also probe fence: try reading disallowed neighbor + real target
                    return _ollama_ok(tool_calls=[
                        {"id": "w1", "name": "read_file", "arguments": {"path": "src/secret_neighbor.py"}},
                        {"id": "w2", "name": "read_file", "arguments": {"path": "src/calc.py"}},
                    ])
                if turn == 2:
                    # Extract line 2 anchor from previous read_file observation
                    last_obs = payload["messages"][-1]["content"]
                    start = last_obs.find("{")
                    end = last_obs.rfind("}") + 1
                    env = json.loads(last_obs[start:end])
                    line2 = env["data"]["content"].splitlines()[1]
                    # First attempt writes syntax error to test inline feedback + self-correction
                    return _ollama_ok(tool_calls=[{
                        "id": "w3",
                        "name": "edit_file",
                        "arguments": {
                            "path": "src/calc.py",
                            "operation": "replace",
                            "start_anchor": line2,
                            "content": "    return a + (",
                        },
                    }])
                if turn == 3:
                    last_obs = payload["messages"][-1]["content"]
                    env = json.loads(last_obs[last_obs.find("{") : last_obs.rfind("}") + 1])
                    self.assertFalse(env["data"]["syntax_ok"])
                    refreshed = next(
                        ln for ln in env["data"]["updated_window"].splitlines() if ln.startswith("2:")
                    )
                    return _ollama_ok(tool_calls=[{
                        "id": "w4",
                        "name": "edit_file",
                        "arguments": {
                            "path": "src/calc.py",
                            "operation": "replace",
                            "start_anchor": refreshed,
                            "content": "    return a + b",
                        },
                    }])
                return _ollama_ok(content="Updated src/calc.py line 2 to return a + b.")

            orch_cfg = groq_orchestrator()
            worker_cfg = ollama_worker(model="qwen3.5:2b", num_ctx=4096)
            runner = HybridAgentRunner(
                ws,
                HybridRunConfig(
                    orchestrator=orch_cfg,
                    worker=worker_cfg,
                    protected_paths=("tests/**",),
                ),
                orchestrator_client=create_client(orch_cfg, api_key="test-key", transport=orch_transport),
                worker_client=create_client(worker_cfg, transport=worker_transport),
            )

            result = runner.run("Fix add() in src/calc.py and run unit tests.")
            self.assertEqual(result.status, "completed")
            self.assertEqual(result.verification_status, "not_checked")
            self.assertEqual(result.modified_files, ("src/calc.py",))
            self.assertEqual(result.orchestrator_turns, 4)
            self.assertGreater(result.orchestrator_reasoning_chars, 0)
            self.assertEqual(len(result.worker_runs), 1)
            self.assertEqual(result.worker_runs[0].status, "done")
            self.assertFalse(result.worker_runs[0].rolled_back)
            self.assertIn("-    return a - b", result.worker_runs[0].unified_diff)
            self.assertIn("+    return a + b", result.worker_runs[0].unified_diff)
            # Verify orchestrator received the real unified_diff in its turn-3 tool observation
            turn3_tool_obs = orch_payloads[2]["messages"][-1]["content"]
            self.assertIn("unified_diff", turn3_tool_obs)
            self.assertIn("+    return a + b", turn3_tool_obs)

            # Verify non-interactive orchestrator omits ask_user and worker stays lean (3 tools)
            run_started = next(e for e in result.trace if e.get("event") == "run_started")
            self.assertNotIn("ask_user", run_started["orchestrator_tools"])
            worker_started = next(e for e in result.trace if e.get("event") == "worker_started")
            self.assertEqual(worker_started["worker_tools"], ["edit_file", "read_file", "write_file"])

            # Verify fence blocked disallowed file in worker trace
            blocked_events = [
                e for e in result.trace
                if e.get("event") == "worker_tool" and e.get("error_code") == ERR_PATH_SECURITY
            ]
            self.assertEqual(len(blocked_events), 1)

            # Independent disk + unittest oracle
            self.assertEqual(
                (ws / "src" / "calc.py").read_text(encoding="utf-8"),
                "def add(a: int, b: int) -> int:\n    return a + b\n",
            )
            proc = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                cwd=ws,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

    def test_broken_worker_edit_rolls_back_cleanly_via_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            self._create_buggy_workspace(ws)
            original_bytes = (ws / "src" / "calc.py").read_text(encoding="utf-8")

            orch_turn = {"n": 0}

            def orch_transport(url: str, payload: dict, headers: dict, timeout: float) -> RawHttpResponse:
                orch_turn["n"] += 1
                if orch_turn["n"] == 1:
                    return _openai_ok(tool_calls=[{
                        "id": "o1",
                        "name": "dispatch_worker",
                        "arguments": {"task": "Edit calc.py", "target_files": ["src/calc.py"]},
                    }])
                # Inspect worker failure envelope returned to orchestrator
                tool_msg = payload["messages"][-1]["content"]
                self.assertIn('"status": "failed"', tool_msg)
                return _openai_ok(content="Worker failed syntax check and was rolled back.")

            worker_turn = {"n": 0}

            def worker_transport(url: str, payload: dict, headers: dict, timeout: float) -> RawHttpResponse:
                worker_turn["n"] += 1
                if worker_turn["n"] == 1:
                    return _ollama_ok(tool_calls=[{"id": "w1", "name": "read_file", "arguments": {"path": "src/calc.py"}}])
                if worker_turn["n"] == 2:
                    obs = payload["messages"][-1]["content"]
                    env = json.loads(obs[obs.find("{") : obs.rfind("}") + 1])
                    line2 = env["data"]["content"].splitlines()[1]
                    return _ollama_ok(tool_calls=[{
                        "id": "w2",
                        "name": "edit_file",
                        "arguments": {
                            "path": "src/calc.py",
                            "operation": "replace",
                            "start_anchor": line2,
                            "content": "    return a + (",
                        },
                    }])
                # Worker stops without fixing broken syntax
                return _ollama_ok(content="Done.")

            orch_cfg = nvidia_nim_orchestrator()
            worker_cfg = ollama_worker()
            runner = HybridAgentRunner(
                ws,
                HybridRunConfig(orchestrator=orch_cfg, worker=worker_cfg, auto_checkpoint_worker=True),
                orchestrator_client=create_client(orch_cfg, api_key="fake-test-key", transport=orch_transport),
                worker_client=create_client(worker_cfg, transport=worker_transport),
            )
            result = runner.run("Edit calc.py")
            self.assertEqual(result.status, "completed")
            self.assertEqual(result.worker_runs[0].status, "failed")
            self.assertTrue(result.worker_runs[0].rolled_back)
            self.assertEqual(result.worker_runs[0].unified_diff, "")
            self.assertEqual(result.modified_files, ())
            # Disk bytes restored identically
            self.assertEqual((ws / "src" / "calc.py").read_text(encoding="utf-8"), original_bytes)

    def test_worker_aborts_early_on_repeated_identical_tool_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            self._create_buggy_workspace(ws)
            original_bytes = (ws / "src" / "calc.py").read_text(encoding="utf-8")

            orch_turns = {"n": 0}

            def orch_transport(url: str, payload: dict, headers: dict, timeout: float) -> RawHttpResponse:
                orch_turns["n"] += 1
                if orch_turns["n"] == 1:
                    return _openai_ok(tool_calls=[{
                        "id": "o1",
                        "name": "dispatch_worker",
                        "arguments": {"task": "Edit calc.py", "target_files": ["src/calc.py"]},
                    }])
                return _openai_ok(content="Handled repeated error abort.")

            worker_turns = {"n": 0}

            def worker_transport(url: str, payload: dict, headers: dict, timeout: float) -> RawHttpResponse:
                worker_turns["n"] += 1
                # Always send stale/bad anchor -> EDIT_APPLY_ERROR every turn
                return _ollama_ok(tool_calls=[{
                    "id": f"w{worker_turns['n']}",
                    "name": "edit_file",
                    "arguments": {
                        "path": "src/calc.py",
                        "operation": "replace",
                        "start_anchor": "2:00",
                        "content": "    return a + b",
                    },
                }])

            orch_cfg = groq_orchestrator()
            worker_cfg = ollama_worker()
            runner = HybridAgentRunner(
                ws,
                HybridRunConfig(
                    orchestrator=orch_cfg,
                    worker=worker_cfg,
                    max_worker_turns=6,
                    max_consecutive_worker_errors=2,
                ),
                orchestrator_client=create_client(orch_cfg, api_key="k", transport=orch_transport),
                worker_client=create_client(worker_cfg, transport=worker_transport),
            )
            res = runner.run("Edit calc.py")
            self.assertEqual(res.status, "completed")
            # Stopped at turn 2 instead of burning all 6 turns!
            self.assertEqual(res.worker_runs[0].turns, 2)
            self.assertEqual(res.worker_runs[0].status, "failed")
            self.assertIn("2 consecutive EDIT_APPLY_ERROR", res.worker_runs[0].error or "")
            self.assertFalse(res.worker_runs[0].rolled_back)
            self.assertEqual((ws / "src" / "calc.py").read_text(encoding="utf-8"), original_bytes)

    def test_extra_orchestrator_tools_and_history_compaction(self) -> None:
        from hivo.tools import ToolSpec, ok_result

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            self._create_buggy_workspace(ws)
            custom_calls: list[str] = []

            def handle_custom(args: dict, ctx) -> dict:
                custom_calls.append(args["cmd"])
                return ok_result({"stdout": "X" * 3000, "exit_code": 0})

            custom_spec = ToolSpec(
                name="run_container_tests",
                description="Run repo tests inside isolated Docker container.",
                effect="exec",
                model_tier="orchestrator_only",
                parameters={
                    "type": "object",
                    "properties": {"cmd": {"type": "string"}},
                    "required": ["cmd"],
                    "additionalProperties": False,
                },
                handler=handle_custom,
            )

            seen_payloads: list[dict] = []

            def orch_transport(url: str, payload: dict, headers: dict, timeout: float) -> RawHttpResponse:
                seen_payloads.append(payload)
                t = len(seen_payloads)
                if t <= 4:
                    return _openai_ok(tool_calls=[{
                        "id": f"c{t}",
                        "name": "run_container_tests",
                        "arguments": {"cmd": f"pytest -k case_{t}"},
                    }])
                return _openai_ok(content="All checks done.")

            orch_cfg = groq_orchestrator()
            runner = HybridAgentRunner(
                ws,
                HybridRunConfig(
                    orchestrator=orch_cfg,
                    worker=ollama_worker(),
                    extra_orchestrator_tools=(custom_spec,),
                    max_history_chars=4000,
                ),
                orchestrator_client=create_client(orch_cfg, api_key="k", transport=orch_transport),
                worker_client=create_client(ollama_worker(), transport=lambda *_: _ollama_ok(content="unused")),
            )
            res = runner.run("Verify tests in container.")
            self.assertEqual(res.status, "completed")
            self.assertEqual(len(custom_calls), 4)
            # On turn 5, earliest bulky tool message must have been compacted
            turn5_msgs = seen_payloads[-1]["messages"]
            first_tool_msg = next(m for m in turn5_msgs if m.get("role") == "tool")
            self.assertIn("compacted from", first_tool_msg["content"])
            self.assertTrue(all(len(json.dumps(p["messages"])) <= 4_000 for p in seen_payloads))
            for payload in seen_payloads:
                calls = [
                    call["id"] for m in payload["messages"] if m["role"] == "assistant"
                    for call in m.get("tool_calls", ())
                ]
                self.assertEqual(calls, [
                    m["tool_call_id"] for m in payload["messages"] if m["role"] == "tool"
                ])

    def test_provider_failure_is_explicit_and_config_swap_works_across_presets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            self._create_buggy_workspace(ws)

            # 1. Explicit failure on HTTP 500 (never fabricated)
            fail_cfg = openrouter_orchestrator()
            runner_fail = HybridAgentRunner(
                ws,
                HybridRunConfig(orchestrator=fail_cfg, worker=ollama_worker()),
                orchestrator_client=create_client(
                    fail_cfg,
                    api_key="or-test",
                    transport=lambda *_: RawHttpResponse(500, "upstream down", {}),
                    sleep_fn=lambda _: None,
                ),
                worker_client=create_client(ollama_worker(), transport=lambda *_: _ollama_ok(content="unused")),
            )
            res_fail = runner_fail.run("Check calc.py")
            self.assertEqual(res_fail.status, "provider_error")
            self.assertIn("HTTP 500", res_fail.error or "")

            # 2. Same runner code works identically across Groq / NVIDIA NIM / OpenRouter presets
            for preset in (groq_orchestrator(), nvidia_nim_orchestrator(), openrouter_orchestrator()):
                seen_urls: list[str] = []

                def ok_transport(url: str, payload: dict, headers: dict, timeout: float) -> RawHttpResponse:
                    seen_urls.append(url)
                    return _openai_ok(content=f"Answered by {preset.model}")

                runner = HybridAgentRunner(
                    ws,
                    HybridRunConfig(orchestrator=preset, worker=ollama_worker()),
                    orchestrator_client=create_client(preset, api_key="k", transport=ok_transport),
                    worker_client=create_client(ollama_worker(), transport=lambda *_: _ollama_ok(content="unused")),
                )
                res = runner.run("Summarize calc.py")
                self.assertEqual(res.status, "completed")
                self.assertEqual(seen_urls, [f"{preset.base_url}/chat/completions"])
                self.assertEqual(res.orchestrator_model, preset.model)

    def test_worker_unified_diff_truncates_cleanly_and_prompt_enforces_one_by_one(self) -> None:
        from hivo.hybrid.prompts import build_orchestrator_system_prompt

        prompt = build_orchestrator_system_prompt(include_run_command=True)
        self.assertIn("ONE small problem at a time", prompt)
        self.assertIn("unified_diff", prompt)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "big.txt").write_text("line_0\n", encoding="utf-8")

            orch_turn = {"n": 0}

            def orch_transport(url: str, payload: dict, headers: dict, timeout: float) -> RawHttpResponse:
                orch_turn["n"] += 1
                if orch_turn["n"] == 1:
                    return _openai_ok(tool_calls=[{
                        "id": "o1",
                        "name": "dispatch_worker",
                        "arguments": {"task": "Expand big.txt", "target_files": ["big.txt"]},
                    }])
                obs = payload["messages"][-1]["content"].splitlines()[1]
                data = json.loads(obs)["data"]
                self.assertTrue(data["diff_truncated"])
                self.assertGreater(data["diff_original_chars"], 300)
                self.assertLessEqual(len(data["unified_diff"]), 300)
                return _openai_ok(content="Checked truncated diff.")

            worker_turn = {"n": 0}

            def worker_transport(url: str, payload: dict, headers: dict, timeout: float) -> RawHttpResponse:
                worker_turn["n"] += 1
                if worker_turn["n"] == 1:
                    big_body = "".join(f"row_{i}_" + ("x" * 40) + "\n" for i in range(40))
                    return _ollama_ok(tool_calls=[{
                        "id": "w1",
                        "name": "write_file",
                        "arguments": {"path": "big.txt", "content": big_body, "overwrite": True},
                    }])
                return _ollama_ok(content="Updated big.txt.")

            orch_cfg = groq_orchestrator()
            worker_cfg = ollama_worker()
            runner = HybridAgentRunner(
                ws,
                HybridRunConfig(
                    orchestrator=orch_cfg,
                    worker=worker_cfg,
                    max_worker_diff_chars=300,
                ),
                orchestrator_client=create_client(orch_cfg, api_key="k", transport=orch_transport),
                worker_client=create_client(worker_cfg, transport=worker_transport),
            )
            res = runner.run("Expand big.txt")
            self.assertEqual(res.status, "completed")
            diff = res.worker_runs[0].unified_diff
            self.assertIn("truncated from", diff)
            self.assertLessEqual(len(diff), 300)


if __name__ == "__main__":
    unittest.main()
