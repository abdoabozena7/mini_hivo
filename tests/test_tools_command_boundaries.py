"""Offline behavioral checks for run_command argument and timeout boundaries."""

from __future__ import annotations

from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from hivo.tools import ERR_COMMAND_REFUSED, ERR_COMMAND_TIMEOUT, ToolContext, execute_tool
from hivo.tools import exec_tool


_WORKSPACE = Path(__file__).resolve().parents[1]
_ECHO = "python -m tests.test_tools_command_boundaries --echo-args"


class TestCommandArguments(unittest.TestCase):
    def test_quoted_filter_and_path_reach_the_child_as_single_arguments(self) -> None:
        path = str(Path("sample tests") / "test_smoke.py")
        command = f'{_ECHO} -k="smoke and fast" "{path}" ""'
        expected = ["-k=smoke and fast", path, ""]
        if os.name == "nt":
            command += r' --output="sample tests\\" --label="say \"hello\""'
            expected += ["--output=sample tests\\", '--label=say "hello"']
        result = execute_tool(
            "run_command",
            {"command": command},
            ToolContext(workspace_root=_WORKSPACE),
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["exit_code"], 7)
        self.assertFalse(result["data"]["timed_out"])
        self.assertEqual(json.loads(result["data"]["stdout"]), expected)
        self.assertEqual(result["data"]["stderr"], "fixed echo diagnostic")

    def test_quoted_arguments_still_undergo_policy_checks(self) -> None:
        ctx = ToolContext(workspace_root=_WORKSPACE, allowed_commands=("python",))
        external_path = _WORKSPACE.parent / "sample outside workspace.txt"
        with patch.object(exec_tool.subprocess, "Popen") as launch:
            for command, reason in (
                (f'{_ECHO} --config="{external_path}"', "escapes the workspace"),
                (f'{_ECHO} --config=".env"', "secret file argument"),
                (f'{_ECHO} -k="unfinished filter', "could not parse command"),
                (f'{_ECHO} -k="smoke and fast" | echo done', "shell composition/redirection token"),
                ('pytest -k="smoke and fast"', "not in the allowed commands list"),
            ):
                with self.subTest(command=command):
                    result = execute_tool("run_command", {"command": command}, ctx)
                    self.assertEqual(result["error_code"], ERR_COMMAND_REFUSED, result)
                    self.assertIn(reason, result["error"])
            launch.assert_not_called()


@unittest.skipUnless(os.name == "nt", "Windows owned job and inherited pipe behavior")
class TestWindowsTimeout(unittest.TestCase):
    def test_exited_launcher_keeps_partial_streams_when_teardown_is_unconfirmed(self) -> None:
        self._assert_timeout_with_exited_launcher(confirmed=False)

    def test_exited_launcher_uses_owned_job_and_reports_confirmed_teardown(self) -> None:
        self._assert_timeout_with_exited_launcher(confirmed=True)

    def test_inherited_pipes_that_never_reach_eof_do_not_block_the_runner(self) -> None:
        command = f"{_ECHO} hold-output"
        proc = Mock(args=command, returncode=0, stdout=BytesIO(), stderr=BytesIO())
        proc.poll.return_value = 0
        job = Mock()
        job.terminate.return_value = False
        job.is_empty.return_value = False
        chunks = {
            proc.stdout: [b"child stdout\r\n"],
            proc.stderr: [b"child stderr\r\n"],
        }
        clock = 0.0

        def advance_clock(seconds: float) -> None:
            nonlocal clock
            clock += seconds

        def read_pipe(pipe: BytesIO) -> bytes | None:
            return chunks[pipe].pop() if chunks[pipe] else None

        with (
            patch.object(exec_tool.subprocess, "Popen", return_value=proc),
            patch.object(exec_tool, "_WindowsJob", return_value=job),
            patch.object(exec_tool, "_resume_windows_process"),
            patch.object(exec_tool, "_read_windows_pipe", side_effect=read_pipe),
            patch.object(exec_tool, "monotonic", side_effect=lambda: clock),
            patch.object(exec_tool, "sleep", side_effect=advance_clock),
            patch.object(exec_tool, "_write_overflow_log", return_value=None),
        ):
            result = execute_tool(
                "run_command", {"command": command, "timeout_sec": 1},
                ToolContext(workspace_root=_WORKSPACE),
            )

        self.assertEqual(result["error_code"], ERR_COMMAND_TIMEOUT)
        self.assertEqual(result["data"]["stdout"], "child stdout")
        self.assertEqual(result["data"]["stderr"], "child stderr")
        self.assertFalse(result["data"]["teardown_confirmed"])
        self.assertGreaterEqual(clock, 1)
        self.assertLessEqual(clock, 6)
        self.assertTrue(proc.stdout.closed and proc.stderr.closed)
        proc.wait.assert_not_called()
        proc.kill.assert_not_called()

    def _assert_timeout_with_exited_launcher(self, *, confirmed: bool) -> None:
        command = f"{_ECHO} hold-output"
        first = subprocess.TimeoutExpired(
            command, 1, output=b"first\r\n", stderr="partial café\r\n".encode("utf-8"),
        )
        last = subprocess.TimeoutExpired(command, 5, output=b"first\r\nsecond")
        proc = Mock(returncode=0)
        proc.poll.return_value = 0
        proc.communicate.side_effect = [first, (last.output, first.stderr) if confirmed else last]
        job = Mock()
        job.terminate.return_value = True
        job.is_empty.return_value = confirmed

        with (
            patch.object(exec_tool.subprocess, "Popen", return_value=proc) as launch,
            patch.object(exec_tool.subprocess, "run") as run_external,
            patch.object(exec_tool, "_WindowsJob", return_value=job) as make_job,
            patch.object(exec_tool, "_resume_windows_process") as resume,
            patch.object(exec_tool, "_WindowsOutput") as capture,
            patch.object(exec_tool, "_write_overflow_log", return_value="@scratch/tool_logs/test.log") as log,
        ):
            capture.return_value.communicate = proc.communicate
            resume.side_effect = make_job.assert_called_once_with
            result = execute_tool(
                "run_command", {"command": command, "timeout_sec": 1},
                ToolContext(workspace_root=_WORKSPACE),
            )

        self.assertEqual(result["error_code"], ERR_COMMAND_TIMEOUT)
        self.assertIsNone(result["data"]["exit_code"])
        self.assertTrue(result["data"]["timed_out"])
        self.assertEqual(result["data"]["stdout"], "first\nsecond")
        self.assertEqual(result["data"]["stderr"], "partial café")
        self.assertIs(result["data"]["teardown_confirmed"], confirmed)
        self.assertIn(
            "teardown confirmed" if confirmed else "teardown could not be confirmed",
            result["hint"],
        )
        log.assert_called_once()
        self.assertEqual(log.call_args.args[1:3], ("first\nsecond", "partial café\n"))
        make_job.assert_called_once_with(proc)
        resume.assert_called_once_with(proc)
        self.assertTrue(launch.call_args.kwargs["creationflags"] & exec_tool._CREATE_SUSPENDED)
        job.terminate.assert_called_once()
        job.close.assert_called_once()
        proc.kill.assert_not_called()
        run_external.assert_not_called()
        self.assertEqual(proc.communicate.call_count, 2)
        self.assertEqual(proc.communicate.call_args_list[0].kwargs["timeout"], 1)
        self.assertIn(proc.communicate.call_args_list[1].kwargs["timeout"], range(1, 6))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--echo-args"]:
        print(json.dumps(sys.argv[2:]))
        print("fixed echo diagnostic", file=sys.stderr)
        raise SystemExit(7)
    else:
        unittest.main()
