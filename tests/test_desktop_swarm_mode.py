"""Controlled desktop integration with the real v2 swarm and scripted model replies."""

from collections import deque
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from hivo.desktop.protocol import VerificationCheckRecord, sha256_hex
from hivo.desktop.runtime_service import MiniHivoDesktopService
from hivo.hybrid.local_swarm import run_local_swarm
from hivo.hybrid.sandbox_verifier import LocalSubprocessSandboxExecutor
from hivo.providers import ModelResponse, TokenUsage


_PROMPT = "Build amounts.py with twice(value), and total.py with combined(a, b) returning twice the sum."
_FILES = {
    "amounts.py": b"def twice(value):\n    return value * 2\n",
    "total.py": b"from amounts import twice\n\ndef combined(a, b):\n    return twice(a + b)\n",
}
_TOPOLOGY = json.dumps({
    "browser_entry": None,
    "modules": [
        {"path": "amounts.py", "responsibility": "Double an integer.", "deps": [], "is_cli": False},
        {"path": "total.py", "responsibility": "Double the sum of two integers.", "deps": ["amounts.py"], "is_cli": False},
    ],
})
_TERMINAL = {"verified", "failed", "failed_provider", "cancelled", "already_verified", "completed"}


def _python(source):
    return f"```python\n{source}```"


_UPSTREAM = (
    _TOPOLOGY,
    "- Export twice(value) returning its input doubled.",
    _python(_FILES["amounts.py"].decode()),
    _python("from amounts import twice\nassert twice(-3) == -6\n"),
    "- Use twice to double the sum of both inputs.",
)
_COMPLETE = (*_UPSTREAM, _python(_FILES["total.py"].decode()),
             _python("from total import combined\nassert combined(1, 2) == 6\n"),
             _python("from amounts import twice\nfrom total import combined\nassert combined(2, 3) == twice(5)\n"))


class _Worker:
    def __init__(self, replies):
        self.replies = deque(replies)
        self.cancel_events = []

    def chat_stream(self, messages, *, on_text_delta, cancel_event, **kwargs):
        self.cancel_events.append(cancel_event)
        reply = self.replies.popleft()
        on_text_delta(reply)
        return ModelResponse(content=reply, finish_reason="stop", usage=TokenUsage(7, 3, 10))


class DesktopSwarmModeTests(unittest.TestCase):
    def setUp(self):
        base = Path.cwd() / f".desktop-swarm-{uuid4().hex}"
        self.workspace = base / "workspace"
        self.workspace.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        self.appdata = base / "appdata"
        self.enterContext(patch.dict(os.environ, {"OLLAMA_BASE_URL": "", "HIVO_WORKER_MODEL": "", "OLLAMA_MODEL": ""}))
        self.sandbox = LocalSubprocessSandboxExecutor(python_executable=sys.executable)
        self.original = b"User-owned bytes.\r\n\xff\x00"
        (self.workspace / "keep.txt").write_bytes(self.original)

    def _submit(self, service, prompt=_PROMPT):
        workspace_id = service.open_workspace(str(self.workspace))["workspace_id"]
        sid = service.create_session(workspace_id)["session_id"]
        service.set_provider_settings({"mode": "hybrid", "ollama": {
            "model": "scripted-local:test", "base_url": "http://127.0.0.1:11435",
        }})
        service.submit_turn(sid, {"message": prompt, "mode": "swarm", "client_message_id": "swarm"})
        return sid

    def _wait(self, service, sid, extra=()):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            state = service.get_session(sid)
            if state["run"]["status"] in _TERMINAL.union(extra):
                return state
            time.sleep(0.01)
        self.fail(f"Swarm run did not reach the expected state: {state['run']}")

    def test_build_verifies_both_modules_and_journals_approved_workspace_changes(self):
        previous = b"# Existing user implementation\ndef twice(value):\n    return value\n"
        (self.workspace / "amounts.py").write_bytes(previous)
        worker = _Worker(_COMPLETE)

        def verify(root, paths, message):
            self.assertEqual(root, self.workspace)
            self.assertEqual(set(paths), set(_FILES))
            for rel, expected in _FILES.items():
                self.assertEqual((root / rel).read_bytes(), expected)
            result = subprocess.run(
                [sys.executable, "-B", "-c", "from total import combined; print(combined(-9, 3))"],
                cwd=root, capture_output=True, timeout=5,
            )
            passed = result.returncode == 0 and result.stdout.strip() == b"-12"
            return VerificationCheckRecord("desktop_python", "python_behavior", "Evaluate the installed modules",
                                           "verified_passed" if passed else "verified_failed", "Checked combined(-9, 3).",
                                           None, paths)

        with MiniHivoDesktopService(
            self.appdata, worker_client_factory=lambda: worker, sandbox_executor=self.sandbox, python_verifier=verify,
        ) as service, patch("hivo.desktop.runtime_service.run_local_swarm", wraps=run_local_swarm) as swarm:
            sid = self._submit(service)
            waiting = self._wait(service, sid, ("waiting_approval",))
            self.assertEqual(waiting["run"]["status"], "waiting_approval", waiting["run"])
            approval, = waiting["approvals"]
            self.assertEqual((approval["target_type"], approval["target_files"]), ("overwrite", ["amounts.py"]))
            self.assertEqual((self.workspace / "amounts.py").read_bytes(), previous)
            self.assertFalse((self.workspace / "total.py").exists())
            self.assertEqual(waiting["diffs"], [])
            self.assertEqual(waiting["checkpoints"], [])

            swarm.assert_called_once()
            stage = swarm.call_args.args[0]
            self.assertEqual(stage.parent, service.scratch_dir)
            self.assertEqual({rel: (stage / rel).read_bytes() for rel in _FILES}, _FILES)
            self.assertEqual(swarm.call_args.kwargs["model"], "scripted-local:test")
            self.assertEqual(swarm.call_args.kwargs["base_url"], "http://127.0.0.1:11435")
            self.assertEqual(swarm.call_args.kwargs["target_files"], tuple(_FILES))
            self.assertIs(swarm.call_args.kwargs["sandbox_executor"], self.sandbox)
            self.assertFalse(swarm.call_args.kwargs["enable_browser_layer"])
            service.resolve_approval(sid, approval["approval_id"], {"decision": "approve"})
            state = self._wait(service, sid)
            self.assertEqual((state["run"]["status"], state["run"]["verification_status"]),
                             ("verified", "verified_passed"), state["run"])
            self.assertEqual(state["run"]["modified_files"], sorted(_FILES))
            self.assertEqual(state["messages"][-1]["token_usage"]["total_tokens"], 80)
            self.assertEqual(len(set(worker.cancel_events)), 1)
            self.assertIsNotNone(worker.cancel_events[0])
            self.assertFalse(worker.replies)
            self.assertFalse(stage.exists())
            self.assertEqual([task["target_files"] for task in state["plan"]["tasks"]], [[rel] for rel in _FILES])
            checks = {check["check_id"]: check for check in state["verification"]}
            self.assertEqual(set(checks), {"desktop_python", "local_swarm_5layer"})
            check = checks["local_swarm_5layer"]
            self.assertEqual((check["kind"], check["status"], set(check["artifacts"])),
                             ("swarm_verification", "verified_passed", set(_FILES)))
            self.assertEqual(check["details"]["role_calls"]["adversarial_falsifier"], 2)
            self.assertTrue(all(diff["verified"] for diff in state["diffs"]))
            self.assertEqual({diff["path"]: diff["post_sha256"] for diff in state["diffs"]},
                             {rel: sha256_hex(content) for rel, content in _FILES.items()})

            events = next(service.event_batches(sid, 0, ephemeral_after=0, stop=lambda: False))
            for rel in _FILES:
                statuses = [event["payload"]["state"] for event in events
                            if event["type"] == "file.diff.updated" and event["payload"]["path"] == rel]
                self.assertEqual(statuses, ["proposed", "written", "verified"])
            self.assertTrue(any(event["type"] == "message.delta" for event in events))
            checkpoint, = state["checkpoints"]
            self.assertEqual(checkpoint["files"], sorted(_FILES))
            service.rollback(sid, checkpoint["checkpoint_id"])
            self.assertEqual((self.workspace / "amounts.py").read_bytes(), previous)
            self.assertFalse((self.workspace / "total.py").exists())
            self.assertEqual((self.workspace / "keep.txt").read_bytes(), self.original)

    def test_inferred_module_targets_are_not_written_without_scope_approval(self):
        worker = _Worker(_COMPLETE)
        with MiniHivoDesktopService(
            self.appdata, worker_client_factory=lambda: worker, sandbox_executor=self.sandbox,
        ) as service, patch("hivo.desktop.runtime_service.run_local_swarm", wraps=run_local_swarm) as swarm:
            sid = self._submit(service, "Build two modules to compute twice the sum of two integers.")
            waiting = self._wait(service, sid, ("waiting_approval",))
            self.assertEqual(waiting["run"]["status"], "waiting_approval", waiting["run"])
            approval, = waiting["approvals"]
            self.assertEqual((approval["target_type"], approval["target_files"]), ("scope_expansion", list(_FILES)))
            self.assertIsNone(swarm.call_args.kwargs["target_files"])
            self.assertTrue(swarm.call_args.kwargs["enable_browser_layer"])
            self.assertEqual(waiting["checkpoints"], [])
            service.resolve_approval(sid, approval["approval_id"], {"decision": "reject"})
            state = self._wait(service, sid)
            self.assertEqual((state["run"]["status"], state["run"]["file_changes"]), ("failed", 0))
            self.assertEqual(state["diffs"], [])
            self.assertEqual({path.name for path in self.workspace.iterdir()}, {"keep.txt"})
            self.assertFalse(swarm.call_args.args[0].exists())

    def test_failed_swarm_keeps_even_a_valid_upstream_module_out_of_the_workspace(self):
        broken = _python("from amounts import twice\n\ndef combined(a, b):\n    return twice(a, b)\n")
        worker = _Worker((*_UPSTREAM, *([broken] * 5)))
        with MiniHivoDesktopService(
            self.appdata, worker_client_factory=lambda: worker, sandbox_executor=self.sandbox,
            python_verifier=lambda *_: self.fail("The desktop verifier must not see rejected swarm outputs."),
        ) as service:
            sid = self._submit(service)
            state = self._wait(service, sid)
            self.assertEqual((state["run"]["status"], state["run"]["verification_status"], state["run"]["file_changes"]),
                             ("failed", "verified_failed", 0), state["run"])
            check, = state["verification"]
            self.assertEqual((check["check_id"], check["status"]), ("local_swarm_5layer", "verified_failed"))
            self.assertGreater(check["details"]["layer_catches"]["layer2_linker"], 0)
            self.assertIn("twice", state["run"]["error"])
            self.assertEqual(state["run"]["error"], check["summary"])
            self.assertEqual(state["diffs"], [])
            self.assertEqual(state["checkpoints"], [])
            self.assertEqual(list(service.scratch_dir.glob("swarm-*")), [])
            self.assertEqual({path.name: path.read_bytes() for path in self.workspace.iterdir()}, {"keep.txt": self.original})
