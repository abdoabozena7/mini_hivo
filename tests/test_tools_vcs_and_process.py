"""Offline behavior checks for opt-in Git inspection and managed process trees."""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from hivo.tools import (
    ERR_COMMAND_REFUSED,
    ERR_INVALID_TARGET,
    ERR_NOT_FOUND,
    ERR_ORACLE_LOCKED,
    ERR_PATH_SECURITY,
    ERR_TOOL_SCHEMA,
    GET_DIFF_SPEC,
    GIT_STATUS_SPEC,
    MANAGE_PROCESS_SPEC,
    ProcessManager,
    ToolContext,
    create_tool_binding,
    make_manage_process_spec,
)


class ToolFixture(unittest.TestCase):
    def setUp(self) -> None:
        fixture = tempfile.TemporaryDirectory(dir=".", prefix="vcs-process-test-")
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.scratch = self.root / "scratch"
        self.ctx = ToolContext(self.workspace, scratch_dir=self.scratch)

    def binding(self, *specs, **caps):
        return create_tool_binding("orchestrator", context=replace(self.ctx, **caps), extra_specs=specs)

    def write(self, name: str, data: bytes) -> Path:
        path = self.workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def result(self, binding, tool: str, **args):
        result, _ = binding.execute_call(tool, args)
        self.assertEqual(set(result), {"ok", "data", "error", "error_code", "hint", "truncated"})
        return result

    def success(self, binding, tool: str, **args):
        result = self.result(binding, tool, **args)
        self.assertTrue(result["ok"], result)
        return result["data"]

    def failure(self, binding, tool: str, code: str, **args):
        result = self.result(binding, tool, **args)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["error_code"], code, result)
        self.assertTrue(result["hint"], result)
        return result

    def scratch_file(self, path: str) -> Path:
        self.assertTrue(path.startswith("@scratch/tool_logs/"), path)
        return self.scratch / path.removeprefix("@scratch/")


class TestGitInspection(ToolFixture):
    def git(self, *args: str) -> bytes:
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", LC_ALL="C")
        proc = subprocess.run(
            ["git", "--no-optional-locks", *args], cwd=self.workspace, env=env,
            stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def repo(self) -> None:
        self.git("init", "-q", "-b", "topic/inspect")
        self.git("config", "core.autocrlf", "false")

    def commit(self) -> None:
        self.git("add", "--all")
        self.git("-c", "user.name=Tool Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")

    def test_extensions_are_opt_in_and_orchestrator_only(self) -> None:
        specs = GIT_STATUS_SPEC, GET_DIFF_SPEC, MANAGE_PROCESS_SPEC
        default = self.binding()
        for spec in specs:
            with self.subTest(spec=spec.name):
                self.assertNotIn(spec.name, {item.name for item in default.specs})
                self.assertEqual(spec.model_tier, "orchestrator_only")
        bound = self.binding(*specs)
        self.assertEqual([spec.name for spec in bound.specs][-3:], [spec.name for spec in specs])
        self.assertEqual(self.success(bound, "manage_process", action="list"), {"processes": []})
        with self.assertRaises(ValueError):
            create_tool_binding("coder_worker", context=self.ctx, extra_specs=specs)

    def test_status_tracks_branch_index_renames_and_untracked_files(self) -> None:
        self.repo()
        bound = self.binding(GIT_STATUS_SPEC)
        self.assertEqual(self.success(bound, "git_status"), {
            "branch": "topic/inspect", "entries": [], "clean": True, "truncated": False,
        })
        self.write("old name.txt", b"old content\n")
        self.write("src/staged.txt", b"before\n")
        self.write("src/unstaged.txt", b"before\n")
        self.commit()
        self.git("mv", "old name.txt", "new name.txt")
        self.write("src/staged.txt", b"staged\n")
        self.git("add", "src/staged.txt")
        self.write("src/unstaged.txt", b"unstaged\n")
        self.write("untracked/utf-\u00e9.txt", b"extra\n")
        index_before = (self.workspace / ".git" / "index").read_bytes()
        status = self.success(bound, "git_status")
        self.assertFalse(status["clean"])
        expected = {"new name.txt": "R ", "src/staged.txt": "M ", "src/unstaged.txt": " M", "untracked/utf-\u00e9.txt": "??"}
        self.assertEqual({entry["path"]: entry["status"] for entry in status["entries"]}, expected)
        scoped = self.success(bound, "git_status", path="src", include_untracked=False)
        self.assertEqual([entry["path"] for entry in scoped["entries"]], ["src/staged.txt", "src/unstaged.txt"])
        self.assertTrue(self.success(bound, "git_status", path="untracked", include_untracked=False)["clean"])
        self.assertEqual(index_before, (self.workspace / ".git" / "index").read_bytes())

    def test_diff_distinguishes_index_worktree_and_literal_paths(self) -> None:
        self.repo()
        target = "a [file].txt"
        self.write(target, b"base\r\n")
        self.write("a f.txt", b"base\n")
        self.commit()
        self.write(target, b"stage\r\n")
        self.git("add", "--", f":(literal){target}")
        self.write(target, "working caf\u00e9\r\n".encode())
        self.write("a f.txt", b"another change\n")
        bound = self.binding(GET_DIFF_SPEC)
        for staged in (False, True):
            with self.subTest(staged=staged):
                flags = ["--staged"] if staged else []
                expected = self.git(
                    "--no-pager", "diff", "--no-ext-diff", "--no-color", *flags, "--", f":(literal){target}",
                ).decode("utf-8")
                result = self.success(bound, "get_diff", staged=staged, path=target)
                self.assertIn("+stage\r\n" if staged else "+working caf\u00e9\r\n", expected)
                self.assertEqual(result, {
                    "unified_diff": expected, "diff_original_chars": len(expected),
                    "diff_truncated": False, "log_path": None,
                })
        self.assertEqual(self.success(bound, "get_diff", path="missing.txt")["unified_diff"], "")

    def test_binary_diff_only_reports_metadata_and_refuses_a_forced_text_patch(self) -> None:
        self.repo()
        self.write("payload.bin", b"\0before\n")
        self.commit()
        self.write("payload.bin", b"\0after\n")
        bound = self.binding(GET_DIFF_SPEC)
        self.assertIn("Binary files", self.success(bound, "get_diff", path="payload.bin")["unified_diff"])
        self.write(".gitattributes", b"payload.bin diff\n")
        self.failure(bound, "get_diff", ERR_INVALID_TARGET, path="payload.bin")
        self.assertFalse(self.scratch.exists())

    def test_overflow_preserves_full_filtered_status_and_diff_in_scratch(self) -> None:
        self.repo()
        targets = (".env", ".env.example", "src/visible.txt")
        for name in targets:
            self.write(name, b"base\n")
        self.commit()
        for name in targets:
            self.write(name, ("value from " + name + "\n").encode())
        status = self.result(self.binding(GIT_STATUS_SPEC, max_list_entries=1), "git_status")
        self.assertTrue(status["ok"] and status["truncated"], status)
        self.assertFalse(status["data"]["clean"])
        self.assertTrue(status["data"]["truncated"])
        self.assertEqual(status["data"]["entries"], [{"path": ".env.example", "status": " M"}])
        match = re.search(r"@scratch/[^']+", status["hint"])
        self.assertIsNotNone(match)
        full = json.loads(self.scratch_file(match.group()).read_bytes())
        self.assertEqual(full["entries"], [{"path": name, "status": " M"} for name in targets[1:]])

        expected = self.git("--no-pager", "diff", "--no-ext-diff", "--no-color", "--", *targets[1:])
        for max_lines, max_chars in ((2, 16_000), (200, 19)):
            with self.subTest(max_lines=max_lines, max_chars=max_chars):
                bound = self.binding(GET_DIFF_SPEC, max_output_chars=max_chars)
                result = self.result(bound, "get_diff", max_lines=max_lines)
                self.assertTrue(result["ok"] and result["truncated"], result)
                data = result["data"]
                self.assertTrue(data["diff_truncated"])
                self.assertEqual(data["diff_original_chars"], len(expected.decode("utf-8")))
                self.assertLessEqual(len(data["unified_diff"]), max_chars)
                self.assertLessEqual(len(data["unified_diff"].splitlines()), max_lines)
                self.assertTrue(expected.decode("utf-8").startswith(data["unified_diff"]))
                self.assertEqual(self.scratch_file(data["log_path"]).read_bytes(), expected)
        self.assertNotIn(b"@scratch", self.git("status", "--porcelain=v1", "-z", "--untracked-files=all"))
        self.assertFalse((self.workspace / "tool_logs").exists())

    def test_traversal_secrets_and_fences_are_enforced_before_patch_output(self) -> None:
        self.repo()
        self.write("collision", b"old regular file\n")
        self.write("other.txt", b"old other\n")
        self.commit()
        (self.workspace / "collision").unlink()
        self.write("collision/.env", b"FIXTURE-SENSITIVE-TEXT\n")
        self.write("collision/allowed.txt", b"visible nested text\n")
        self.write("other.txt", b"fenced out text\n")
        self.git("add", "--all")
        bound = self.binding(GIT_STATUS_SPEC, GET_DIFF_SPEC)
        for tool in ("git_status", "get_diff"):
            for path in (str(Path("..") / "outside.txt"), "collision/.env"):
                with self.subTest(tool=tool, path=path):
                    self.failure(bound, tool, ERR_PATH_SECURITY, path=path)
        filtered = self.success(bound, "get_diff", staged=True)["unified_diff"]
        self.assertIn("-old regular file", filtered)
        self.assertIn("+visible nested text", filtered)
        self.assertNotIn("collision/.env", filtered)
        self.assertNotIn("FIXTURE-SENSITIVE-TEXT", filtered)

        fenced = self.binding(GIT_STATUS_SPEC, GET_DIFF_SPEC, allowed_paths=("collision/allowed.txt",))
        self.failure(fenced, "get_diff", ERR_PATH_SECURITY, path="other.txt")
        self.assertEqual(self.success(fenced, "git_status")["entries"], [{"path": "collision/allowed.txt", "status": "A "}])
        self.assertNotIn("fenced out text", self.success(fenced, "get_diff", staged=True)["unified_diff"])

    def test_non_git_and_invalid_args_return_hints_without_using_ambient_repo(self) -> None:
        bound = self.binding(GIT_STATUS_SPEC, GET_DIFF_SPEC)
        with patch.dict(os.environ, {"GIT_DIR": str(self.root / "irrelevant.git")}):
            self.failure(bound, "git_status", ERR_INVALID_TARGET)
            self.failure(bound, "get_diff", ERR_INVALID_TARGET)
        self.failure(bound, "git_status", ERR_TOOL_SCHEMA, include_untracked="false")
        self.failure(bound, "get_diff", ERR_TOOL_SCHEMA, max_lines=False)
        self.failure(bound, "get_diff", ERR_TOOL_SCHEMA, max_lines=0)

    def test_inspection_ignores_ambient_git_overrides_and_external_filters(self) -> None:
        self.repo()
        self.write("tracked.txt", b"first\n")
        self.commit()
        self.write(".gitattributes", b"tracked.txt filter=fixture\n")
        self.write("tracked.txt", b"latest\n")
        self.git("config", "filter.fixture.clean", "false")
        self.git("config", "filter.fixture.required", "true")
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "tracked.txt").write_bytes(b"outside the workspace\n")
        self.git("config", "core.worktree", str(elsewhere))
        bound = self.binding(GIT_STATUS_SPEC, GET_DIFF_SPEC)
        with patch.dict(os.environ, {"GIT_DIR": str(self.root / "wrong.git"), "GIT_CONFIG_COUNT": "invalid"}):
            status = self.success(bound, "git_status")
            diff = self.success(bound, "get_diff", path="tracked.txt")
        self.assertIn({"path": "tracked.txt", "status": " M"}, status["entries"])
        self.assertIn("+latest", diff["unified_diff"])


class TestManagedProcesses(ToolFixture):
    def setUp(self) -> None:
        super().setUp()
        self.manager = ProcessManager(max_concurrent=1)
        self.addCleanup(self.manager.close_all)
        self.spec = make_manage_process_spec(self.manager)
        self.bound = self.binding(self.spec)

    def manage(self, action: str, **args):
        return self.success(self.bound, "manage_process", action=action, **args)

    def wait_for(self, condition) -> None:
        deadline = monotonic() + 8
        while monotonic() < deadline:
            if condition():
                return
            sleep(0.025)
        self.fail("The expected process state was not observed.")

    def start_tree(self, name: str, *, exit_flag: str = ""):
        self.write("child.py", b"""from pathlib import Path
import sys
import time

mark = Path(sys.argv[1])
while True:
    with mark.open('ab') as stream:
        stream.write(b'.')
    time.sleep(0.025)
""")
        self.write("launcher.py", b"""import os
import subprocess
import sys
import time

assert not sys.stdin.read()
assert os.getenv('HIVO_TEST_TOKEN') is None
print('launcher stdout')
print('launcher stderr', file=sys.stderr)
subprocess.Popen([sys.executable, 'child.py', sys.argv[1]])
if len(sys.argv) > 2:
    from pathlib import Path
    while not Path(sys.argv[2]).exists():
        time.sleep(0.025)
else:
    time.sleep(30)
""")
        with patch.dict(os.environ, {"HIVO_TEST_TOKEN": "synthetic-test-value"}):
            process = self.manage("start", command=f"python launcher.py {name} {exit_flag}".rstrip())
        marker = self.workspace / name
        self.wait_for(lambda: marker.is_file() and marker.stat().st_size >= 2)
        return process, marker

    def assert_tree_stopped(self, marker: Path) -> None:
        sleep(0.1)
        length = marker.stat().st_size
        sleep(0.25)
        self.assertEqual(marker.stat().st_size, length, "a descendant continued to write after teardown")

    def test_background_logs_stop_and_close_all_kill_descendants(self) -> None:
        proc, marker = self.start_tree("stop-heartbeat.txt")
        process_id = proc["process_id"]
        self.assertTrue(self.manage("status", process_id=process_id)["running"])
        self.assertEqual(self.manage("list")["processes"], [proc])
        self.failure(self.bound, "manage_process", ERR_INVALID_TARGET, action="start", command="python launcher.py duplicate.txt")
        other = self.binding(self.spec, allowed_commands=("node",))
        self.failure(other, "manage_process", ERR_NOT_FOUND, action="logs", process_id=process_id)
        self.assertEqual(self.success(other, "manage_process", action="list")["processes"], [])

        log = self.scratch_file(proc["log_path"])
        expected = log.read_bytes().decode("utf-8")
        self.assertEqual(expected.splitlines(), ["launcher stdout", "launcher stderr"])
        tail = self.result(self.bound, "manage_process", action="logs", process_id=process_id, max_lines=1)
        self.assertTrue(tail["ok"] and tail["truncated"], tail)
        self.assertEqual(tail["data"]["output"], expected.splitlines(keepends=True)[-1])
        tiny = self.binding(self.spec, max_output_chars=5)
        self.assertEqual(self.success(tiny, "manage_process", action="logs", process_id=process_id)["output"], expected[-5:])

        stopped = self.manage("stop", process_id=process_id)
        self.assertEqual(stopped["status"], "stopped")
        self.assertFalse(stopped["running"])
        self.assert_tree_stopped(marker)
        self.assertEqual(log.read_bytes().decode("utf-8"), expected)

        second, second_marker = self.start_tree("close-heartbeat.txt")
        self.manager.close_all()
        self.assertEqual(self.manage("status", process_id=second["process_id"])["status"], "stopped")
        self.assert_tree_stopped(second_marker)

    def test_context_timeout_kills_descendants_without_another_tool_call(self) -> None:
        self.bound = self.binding(self.spec, timeout_sec=2)
        proc, marker = self.start_tree("timeout-heartbeat.txt")
        sleep(2.1)
        self.assert_tree_stopped(marker)
        self.assertEqual(self.manage("status", process_id=proc["process_id"])["status"], "timed_out")

    def test_launcher_exit_does_not_leave_an_owned_descendant_running(self) -> None:
        proc, marker = self.start_tree("orphan-heartbeat.txt", exit_flag="launcher-may-exit.txt")
        self.write("launcher-may-exit.txt", b"")
        process_id = proc["process_id"]
        self.wait_for(lambda: not self.manage("status", process_id=process_id)["running"])
        self.assertEqual(self.manage("stop", process_id=process_id)["status"], "exited")
        self.assert_tree_stopped(marker)

    def test_natural_exit_preserves_exit_code_and_releases_capacity(self) -> None:
        self.write("exit.py", b"raise SystemExit(7)\n")
        first = self.manage("start", command="python exit.py")
        process_id = first["process_id"]
        self.wait_for(lambda: not self.manage("status", process_id=process_id)["running"])
        stopped = self.manage("stop", process_id=process_id)
        self.assertEqual((stopped["status"], stopped["exit_code"]), ("exited", 7))
        self.assertNotEqual(self.manage("start", command="python exit.py")["process_id"], process_id)

    def test_bad_arguments_are_refused_before_any_log_or_launch(self) -> None:
        for args in ({"action": "kill"}, {"action": "logs"}, {"action": "start"}, {"action": "list", "max_lines": 0}):
            with self.subTest(args=args):
                self.failure(self.bound, "manage_process", ERR_TOOL_SCHEMA, **args)
        self.failure(self.bound, "manage_process", ERR_NOT_FOUND, action="status", process_id="missing")
        self.write("fixture.py", b"raise SystemExit('must not launch')\n")
        for suffix in (' | echo no', ' & echo no', ' --target=".env"', ' "../outside.txt"'):
            with self.subTest(suffix=suffix):
                self.failure(self.bound, "manage_process", ERR_COMMAND_REFUSED, action="start", command="python fixture.py" + suffix)
        if os.name == "nt":
            self.failure(
                self.bound, "manage_process", ERR_PATH_SECURITY, action="start", command="python fixture.py .env:stream",
            )
        locked = self.binding(self.spec, protected_paths=("oracle.txt",))
        self.failure(locked, "manage_process", ERR_ORACLE_LOCKED, action="start", command="python fixture.py oracle.txt")
        self.assertFalse(self.scratch.exists())
        self.assertEqual(self.manage("list")["processes"], [])


if __name__ == "__main__":
    unittest.main()
