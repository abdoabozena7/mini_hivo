"""Offline unit tests for Layer 3 sandboxed runtime, import-purity, CLI, and probe verification."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from hivo.hybrid.sandbox_verifier import (
    DEFAULT_SANDBOX_IMAGE,
    MAX_FAILURE_SUMMARY_CHARS,
    MAX_SANDBOX_OUTPUT_CHARS,
    DockerSandboxExecutor,
    LocalSubprocessSandboxExecutor,
    SandboxExecutor,
    SandboxProbeResult,
    _CONTAINER_HARNESS_SCRIPT,
    detect_candidate_runtime_crash,
    is_probe_self_error,
    run_sandbox_probe,
    summarize_probe_failure,
    verify_module_runtime,
)
from hivo.hybrid.swarm_types import ArtifactCertificate


_REPO_ROOT = Path(__file__).resolve().parents[1]
_HAS_NODE = shutil.which("node") is not None


class TestSandboxImportBoundary(unittest.TestCase):
    def test_imports_only_stdlib_and_swarm_types(self) -> None:
        code = (
            "import sys\n"
            "class _StrictFinder:\n"
            "    def find_spec(self, fullname, path=None, target=None):\n"
            "        if fullname == 'mini':\n"
            "            raise ModuleNotFoundError(fullname)\n"
            "        if fullname.startswith('hivo.') and fullname not in {\n"
            "            'hivo.hybrid', 'hivo.hybrid.swarm_types', 'hivo.hybrid.sandbox_verifier'\n"
            "        }:\n"
            "            raise ModuleNotFoundError(f'Blocked import: {fullname}')\n"
            "import importlib.util\n"
            "spec = importlib.util.spec_from_file_location(\n"
            "    'hivo.hybrid.swarm_types', 'hivo/hybrid/swarm_types.py'\n"
            ")\n"
            "mod_st = importlib.util.module_from_spec(spec)\n"
            "sys.modules['hivo'] = type(sys)('hivo')\n"
            "sys.modules['hivo.hybrid'] = type(sys)('hivo.hybrid')\n"
            "sys.modules['hivo.hybrid.swarm_types'] = mod_st\n"
            "spec.loader.exec_module(mod_st)\n"
            "sys.meta_path.insert(0, _StrictFinder())\n"
            "spec_sv = importlib.util.spec_from_file_location(\n"
            "    'hivo.hybrid.sandbox_verifier', 'hivo/hybrid/sandbox_verifier.py'\n"
            ")\n"
            "mod_sv = importlib.util.module_from_spec(spec_sv)\n"
            "sys.modules['hivo.hybrid.sandbox_verifier'] = mod_sv\n"
            "spec_sv.loader.exec_module(mod_sv)\n"
            "assert hasattr(mod_sv, 'verify_module_runtime')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", code],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class TestDockerSandboxExecutorMocked(unittest.TestCase):
    def test_docker_command_security_flags_and_stdin_payload(self) -> None:
        executor = DockerSandboxExecutor()
        self.assertIsInstance(executor, SandboxExecutor)
        self.assertEqual(executor.image, DEFAULT_SANDBOX_IMAGE)
        self.assertEqual(executor.timeout_sec, 15.0)

        files = {"pkg/math_ops.py": b"def add(a, b):\n    return a + b\n"}
        fake_stdout = json.dumps(
            {
                "returncode": 0,
                "stdout": "",
                "stderr": "",
                "timed_out": False,
                "error": None,
            }
        ).encode("utf-8")

        with patch("hivo.hybrid.sandbox_verifier.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=fake_stdout,
                stderr=b"",
            )
            res = executor.execute(files, "python", "from pkg import math_ops; assert math_ops.add(2, 3) == 5")

        self.assertTrue(res.passed)
        self.assertEqual(res.returncode, 0)
        self.assertFalse(res.timed_out)

        mock_run.assert_called_once()
        call_args, call_kwargs = mock_run.call_args
        cmd = call_args[0]
        joined = " ".join(cmd)

        self.assertEqual(cmd[:2], ["docker", "run"])
        self.assertIn("--rm", cmd)
        self.assertIn("--pull never", joined)
        self.assertIn("--network none", joined)
        self.assertIn("--read-only", cmd)
        self.assertIn("--cap-drop ALL", joined)
        self.assertIn("--security-opt no-new-privileges", joined)
        self.assertIn("--pids-limit 64", joined)
        self.assertIn("--memory 256m", joined)
        self.assertIn("--cpus 1", joined)
        self.assertIn("--user 65534:65534", joined)
        self.assertIn("--tmpfs /tmp:rw,noexec,nosuid,size=24m,mode=1777", joined)
        self.assertIn("-i", cmd)
        self.assertIn("--entrypoint /usr/bin/python3", joined)
        self.assertIn(DEFAULT_SANDBOX_IMAGE, cmd)
        self.assertEqual(cmd[-4:-1], ["-I", "-B", "-c"])
        self.assertEqual(call_kwargs["timeout"], 15.0)

        stdin_payload = json.loads(call_kwargs["input"].decode("utf-8"))
        self.assertEqual(stdin_payload["language"], "python")
        self.assertEqual(stdin_payload["per_run_timeout"], 5.0)
        self.assertEqual(
            base64.b64decode(stdin_payload["files"]["pkg/math_ops.py"]),
            files["pkg/math_ops.py"],
        )

    def test_docker_executor_handles_timeout_and_truncates_output(self) -> None:
        executor = DockerSandboxExecutor()
        oversized_stderr = "E" * 5000

        with patch("hivo.hybrid.sandbox_verifier.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps(
                    {
                        "returncode": -1,
                        "stdout": "O" * 3500,
                        "stderr": oversized_stderr,
                        "timed_out": True,
                        "error": None,
                    }
                ).encode("utf-8"),
                stderr=b"",
            )
            res = executor.execute({"a.py": b"x = 1\n"}, "python", "while True: pass")

        self.assertFalse(res.passed)
        self.assertTrue(res.timed_out)
        self.assertLessEqual(len(res.stdout), MAX_SANDBOX_OUTPUT_CHARS)
        self.assertLessEqual(len(res.stderr), MAX_SANDBOX_OUTPUT_CHARS)

    def test_container_harness_rejects_unsafe_paths_inside_isolated_interpreter(self) -> None:
        for bad_path in ("../escape.py", "/etc/passwd", "a/b/c/d/too_deep.py", "pkg\\win.py"):
            payload = json.dumps(
                {
                    "files": {bad_path: base64.b64encode(b"x = 1\n").decode("ascii")},
                    "language": "python",
                    "script": "print('hi')",
                    "per_run_timeout": 2.0,
                }
            ).encode("utf-8")
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", _CONTAINER_HARNESS_SCRIPT],
                input=payload,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            parsed = json.loads(proc.stdout.decode("utf-8"))
            self.assertEqual(parsed["returncode"], -1)
            self.assertIsNotNone(parsed["error"])
            self.assertIn("ValueError", parsed["error"])

    def test_invalid_docker_image_flag_injection_rejected(self) -> None:
        with self.assertRaises(ValueError):
            DockerSandboxExecutor(image="--privileged")


class TestLayer3ModuleVerification(unittest.TestCase):
    def setUp(self) -> None:
        self.executor = LocalSubprocessSandboxExecutor(timeout_sec=2.0)

    def test_pure_python_module_with_main_guard_and_nested_package_passes(self) -> None:
        files = {
            "pkg/__init__.py": b"",
            "pkg/clock.py": (
                b"def parse_minutes(hhmm: str) -> int:\n"
                b"    h, m = hhmm.split(':')\n"
                b"    return int(h) * 60 + int(m)\n\n"
                b"if __name__ == '__main__':\n"
                b"    print(parse_minutes('09:30'))\n"
            ),
        }
        cert = ArtifactCertificate(
            path="pkg/clock.py",
            language="python",
            exports=("parse_minutes",),
            has_main=True,
        )
        verdict = verify_module_runtime(
            files,
            "pkg/clock.py",
            cert,
            is_cli=False,
            executor=self.executor,
        )
        self.assertEqual(verdict.layer, "layer3_sandbox")
        self.assertTrue(verdict.passed, verdict.issues)
        self.assertEqual(verdict.issues, ())
        self.assertEqual(verdict.target_file, "pkg/clock.py")

        # Depth-3 nested directory succeeds; depth-4 nested directory fails closed
        depth3_files = {"a/b/c/mod.py": b"ANSWER = 42\n"}
        depth3_verdict = verify_module_runtime(
            depth3_files,
            "a/b/c/mod.py",
            ArtifactCertificate(path="a/b/c/mod.py", language="python", exports=("ANSWER",)),
            executor=self.executor,
        )
        self.assertTrue(depth3_verdict.passed, depth3_verdict.issues)

        depth4_res = run_sandbox_probe(
            {"a/b/c/d/mod.py": b"ANSWER = 42\n"},
            "python",
            "assert True",
            executor=self.executor,
        )
        self.assertFalse(depth4_res.passed)
        self.assertIsNotNone(depth4_res.error)

    def test_catches_top_level_print_side_effect_on_python_import(self) -> None:
        files = {
            "calc.py": (
                b"def add(a: int, b: int) -> int:\n"
                b"    return a + b\n\n"
                b"print('debug')\n"
            )
        }
        cert = ArtifactCertificate(path="calc.py", language="python", exports=("add",))
        verdict = verify_module_runtime(files, "calc.py", cert, executor=self.executor)
        self.assertFalse(verdict.passed)
        self.assertTrue(any("stdout" in issue and "debug" in issue for issue in verdict.issues), verdict.issues)

    def test_catches_missing_python_export(self) -> None:
        files = {"calc.py": b"def add(a, b):\n    return a + b\n"}
        cert = ArtifactCertificate(
            path="calc.py",
            language="python",
            exports=("add", "subtract"),
        )
        verdict = verify_module_runtime(files, "calc.py", cert, executor=self.executor)
        self.assertFalse(verdict.passed)
        self.assertTrue(any("subtract" in issue for issue in verdict.issues), verdict.issues)

    def test_catches_python_runtime_import_error_and_top_level_input(self) -> None:
        crash_files = {"broken.py": b"VALUE = 1 / 0\n"}
        cert = ArtifactCertificate(path="broken.py", language="python", exports=("VALUE",))
        verdict = verify_module_runtime(crash_files, "broken.py", cert, executor=self.executor)
        self.assertFalse(verdict.passed)
        self.assertTrue(any("ZeroDivisionError" in issue for issue in verdict.issues), verdict.issues)

        input_files = {"prompt_on_import.py": b"NAME = input('Your name: ')\n"}
        input_cert = ArtifactCertificate(path="prompt_on_import.py", language="python", exports=("NAME",))
        input_verdict = verify_module_runtime(
            input_files,
            "prompt_on_import.py",
            input_cert,
            executor=self.executor,
        )
        self.assertFalse(input_verdict.passed)
        self.assertTrue(any("EOFError" in issue for issue in input_verdict.issues), input_verdict.issues)

    def test_catches_infinite_loop_timeout_on_import(self) -> None:
        fast_timeout_executor = LocalSubprocessSandboxExecutor(timeout_sec=0.4)
        files = {"hang.py": b"while True:\n    pass\n"}
        cert = ArtifactCertificate(path="hang.py", language="python", exports=())

        probe_res = run_sandbox_probe(files, "python", "import hang", executor=fast_timeout_executor)
        self.assertFalse(probe_res.passed)
        self.assertTrue(probe_res.timed_out)

        verdict = verify_module_runtime(files, "hang.py", cert, executor=fast_timeout_executor)
        self.assertFalse(verdict.passed)
        self.assertTrue(any("timed out" in issue.lower() for issue in verdict.issues), verdict.issues)

    def test_python_cli_zero_arg_graceful_stderr_vs_stdout_error_and_crash(self) -> None:
        cert = ArtifactCertificate(path="cli.py", language="python", exports=(), has_main=True)

        # 1. Graceful CLI writing usage error to stderr and exiting non-zero -> PASS
        good_cli = {
            "cli.py": (
                b"import sys\n"
                b"if len(sys.argv) < 2:\n"
                b"    print('Usage: cli.py <name>', file=sys.stderr)\n"
                b"    sys.exit(2)\n"
                b"print('Hello', sys.argv[1])\n"
            )
        }
        good_verdict = verify_module_runtime(
            good_cli,
            "cli.py",
            cert,
            is_cli=True,
            executor=self.executor,
        )
        self.assertTrue(good_verdict.passed, good_verdict.issues)

        # 2. Bad CLI writing error message to stdout on missing args -> FAIL
        stdout_err_cli = {
            "cli.py": (
                b"import sys\n"
                b"if len(sys.argv) < 2:\n"
                b"    print('Error: missing required file argument')\n"
                b"    sys.exit(1)\n"
            )
        }
        stdout_verdict = verify_module_runtime(
            stdout_err_cli,
            "cli.py",
            cert,
            is_cli=True,
            executor=self.executor,
        )
        self.assertFalse(stdout_verdict.passed)
        self.assertTrue(any("stdout" in issue for issue in stdout_verdict.issues), stdout_verdict.issues)

        # 3. Bad CLI crashing with unhandled IndexError on sys.argv[1] -> FAIL
        crash_cli = {"cli.py": b"import sys\nprint(sys.argv[1].upper())\n"}
        crash_verdict = verify_module_runtime(
            crash_cli,
            "cli.py",
            cert,
            is_cli=True,
            executor=self.executor,
        )
        self.assertFalse(crash_verdict.passed)
        self.assertTrue(any("IndexError" in issue for issue in crash_verdict.issues), crash_verdict.issues)

    @unittest.skipUnless(_HAS_NODE, "Node.js is required for offline JS sandbox tests")
    def test_javascript_pure_modules_browser_skip_and_cli_checks(self) -> None:
        # 1. Pure JS module using globalThis namespace + pure model inside browser project
        pure_model = {
            "model.js": (
                b"// Pure state model (no document.getElementById usage)\n"
                b"function createTask(title) { return { title: String(title).trim(), done: false }; }\n"
                b"globalThis.TaskModel = { createTask };\n"
                b"if (typeof module !== 'undefined' && module.exports) {\n"
                b"  module.exports = globalThis.TaskModel;\n"
                b"}\n"
            )
        }
        model_cert = ArtifactCertificate(
            path="model.js",
            language="javascript",
            exports=("createTask",),
            namespaces=("TaskModel",),
        )
        verdict = verify_module_runtime(
            pure_model,
            "model.js",
            model_cert,
            has_browser_dom=True,
            executor=self.executor,
        )
        self.assertTrue(verdict.passed, verdict.issues)

        # 2. Pure JS module with accidental top-level console.log caught even when has_browser_dom=True
        noisy_model = {
            "model.js": (
                b"console.log('debug init');\n"
                b"module.exports = { createTask: (t) => ({ title: t }) };\n"
            )
        }
        noisy_verdict = verify_module_runtime(
            noisy_model,
            "model.js",
            ArtifactCertificate(path="model.js", language="javascript", exports=("createTask",)),
            has_browser_dom=True,
            executor=self.executor,
        )
        self.assertFalse(noisy_verdict.passed)
        self.assertTrue(any("stdout" in issue for issue in noisy_verdict.issues), noisy_verdict.issues)

        # 3. Browser UI controller referencing document. and localStorage. skipped when has_browser_dom=True
        ui_files = {
            "app.js": (
                b"const root = document.getElementById('app');\n"
                b"const raw = localStorage.getItem('tasks');\n"
                b"root.textContent = raw || '';\n"
            )
        }
        ui_cert = ArtifactCertificate(path="app.js", language="javascript", exports=())
        ui_verdict = verify_module_runtime(
            ui_files,
            "app.js",
            ui_cert,
            has_browser_dom=True,
            executor=self.executor,
        )
        self.assertTrue(ui_verdict.passed, ui_verdict.issues)

        # 3b. Pre-existing Node globals (e.g. fetch) must not falsely satisfy missing exports
        empty_js_verdict = verify_module_runtime(
            {"net.js": b"// empty\n"},
            "net.js",
            ArtifactCertificate(path="net.js", language="javascript", exports=("fetch",)),
            executor=self.executor,
        )
        self.assertFalse(empty_js_verdict.passed)
        self.assertTrue(any("fetch" in issue for issue in empty_js_verdict.issues), empty_js_verdict.issues)

        # 4. Node CLI crashing with TypeError: Cannot read properties of undefined vs writing error to stdout
        js_cli_cert = ArtifactCertificate(path="cli.js", language="javascript")
        undef_cli = {"cli.js": b"const arg = process.argv[2].trim();\nconsole.log(arg);\n"}
        undef_verdict = verify_module_runtime(
            undef_cli,
            "cli.js",
            js_cli_cert,
            is_cli=True,
            executor=self.executor,
        )
        self.assertFalse(undef_verdict.passed)
        self.assertTrue(
            any("Cannot read properties of undefined" in issue for issue in undef_verdict.issues),
            undef_verdict.issues,
        )

        stdout_js_cli = {
            "cli.js": (
                b"if (process.argv.length < 3) {\n"
                b"  console.log('Usage: node cli.js <arg>');\n"
                b"  process.exit(1);\n"
                b"}\n"
            )
        }
        stdout_js_verdict = verify_module_runtime(
            stdout_js_cli,
            "cli.js",
            js_cli_cert,
            is_cli=True,
            executor=self.executor,
        )
        self.assertFalse(stdout_js_verdict.passed)
        self.assertTrue(any("stdout" in issue for issue in stdout_js_verdict.issues), stdout_js_verdict.issues)

    @unittest.skipUnless(_HAS_NODE, "Node.js is required for offline JS sandbox tests")
    def test_javascript_preloads_upstream_globalthis_modules_when_has_browser_dom(self) -> None:
        files = {
            "board_engine.js": (
                b"globalThis.KanbanEngine = {\n"
                b"  createBoard() { return { todo: ['spec'], done: [] }; },\n"
                b"  countCards(board) { return board.todo.length + board.done.length; }\n"
                b"};\n"
            ),
            "app.js": (
                b"const mount = document.getElementById('board');\n"
                b"mount.textContent = String(localStorage.getItem('board') || '');\n"
            ),
            "metrics.js": (
                b"const KanbanEngine = globalThis.KanbanEngine;\n"
                b"const DEFAULT_SNAPSHOT = KanbanEngine.createBoard();\n"
                b"function totalCards(board = DEFAULT_SNAPSHOT) {\n"
                b"  return KanbanEngine.countCards(board);\n"
                b"}\n"
                b"globalThis.KanbanMetrics = { totalCards };\n"
            ),
        }
        metrics_cert = ArtifactCertificate(
            path="metrics.js",
            language="javascript",
            exports=("KanbanMetrics.totalCards",),
            namespaces=("KanbanMetrics",),
        )
        verdict = verify_module_runtime(
            files,
            "metrics.js",
            metrics_cert,
            has_browser_dom=True,
            executor=self.executor,
            timeout_sec=1.5,
        )
        self.assertTrue(verdict.passed, verdict.issues)

        # Also verify re-importing upstream `board_engine.js` during full-bundle cross-check stays clean.
        engine_cert = ArtifactCertificate(
            path="board_engine.js",
            language="javascript",
            exports=("KanbanEngine.createBoard", "KanbanEngine.countCards"),
            namespaces=("KanbanEngine",),
        )
        engine_verdict = verify_module_runtime(
            files,
            "board_engine.js",
            engine_cert,
            has_browser_dom=True,
            executor=self.executor,
        )
        self.assertTrue(engine_verdict.passed, engine_verdict.issues)

    def test_timeout_sec_clamps_execution_timeout(self) -> None:
        slow_executor = LocalSubprocessSandboxExecutor(timeout_sec=10.0)
        hang_files = {"hang.py": b"while True:\n    pass\n"}
        cert = ArtifactCertificate(path="hang.py", language="python", exports=())

        verdict = verify_module_runtime(
            hang_files,
            "hang.py",
            cert,
            executor=slow_executor,
            timeout_sec=0.35,
        )
        self.assertFalse(verdict.passed)
        self.assertTrue(any("timed out" in issue.lower() for issue in verdict.issues), verdict.issues)

        docker_exec = DockerSandboxExecutor(timeout_sec=15.0, per_run_timeout_sec=5.0)
        fake_stdout = json.dumps(
            {
                "returncode": 0,
                "stdout": "",
                "stderr": "",
                "timed_out": False,
                "error": None,
            }
        ).encode("utf-8")
        with patch("hivo.hybrid.sandbox_verifier.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=fake_stdout,
                stderr=b"",
            )
            ok = verify_module_runtime(
                {"ok.py": b"X = 1\n"},
                "ok.py",
                ArtifactCertificate(path="ok.py", language="python", exports=("X",)),
                executor=docker_exec,
                timeout_sec=2.25,
            )
            self.assertTrue(ok.passed, ok.issues)
            _, kwargs = mock_run.call_args
            self.assertEqual(kwargs["timeout"], 2.25)
            payload = json.loads(kwargs["input"].decode("utf-8"))
            self.assertEqual(payload["per_run_timeout"], 2.25)

            # Larger `timeout_sec` clamps to `docker_exec`'s configured caps (15.0 / 5.0).
            verify_module_runtime(
                {"ok.py": b"X = 1\n"},
                "ok.py",
                ArtifactCertificate(path="ok.py", language="python", exports=("X",)),
                executor=docker_exec,
                timeout_sec=90.0,
            )
            _, kwargs_hi = mock_run.call_args
            self.assertEqual(kwargs_hi["timeout"], 15.0)
            payload_hi = json.loads(kwargs_hi["input"].decode("utf-8"))
            self.assertEqual(payload_hi["per_run_timeout"], 5.0)


class TestSandboxProbeRunnerAndSanitization(unittest.TestCase):
    def setUp(self) -> None:
        self.executor = LocalSubprocessSandboxExecutor(timeout_sec=2.0)

    def test_python_probe_execution_and_sanitized_traceback(self) -> None:
        files = {
            "discount.py": (
                b"def apply_discount(total: float, pct: float) -> float:\n"
                b"    return total + (total * pct / 100.0)\n"
            )
        }
        pass_res = run_sandbox_probe(
            files,
            "python",
            "import discount\nassert isinstance(discount.apply_discount(100.0, 10.0), float)\n",
            executor=self.executor,
        )
        self.assertTrue(pass_res.passed)
        self.assertEqual(summarize_probe_failure(pass_res), "")

        fail_res = run_sandbox_probe(
            files,
            "python",
            "import discount\nactual = discount.apply_discount(100.0, 10.0)\nassert actual == 90.0, f'got {actual}'\n",
            executor=self.executor,
        )
        self.assertFalse(fail_res.passed)
        self.assertNotEqual(fail_res.returncode, 0)
        self.assertNotIn("hivo_sandbox_", fail_res.stderr)
        self.assertNotIn(tempfile.gettempdir(), fail_res.stderr)

        summary = summarize_probe_failure(fail_res)
        self.assertLessEqual(len(summary), MAX_FAILURE_SUMMARY_CHARS)
        self.assertIn("AssertionError: got 110.0", summary)
        self.assertNotIn("hivo_sandbox_", summary)
        self.assertNotIn(tempfile.gettempdir(), summary)

    @unittest.skipUnless(_HAS_NODE, "Node.js is required for offline JS probe tests")
    def test_node_probe_execution_and_sanitized_traceback(self) -> None:
        files = {
            "quote.js": (
                b"function formatCents(cents) {\n"
                b"  if (cents < 0) throw new Error('Negative cents');\n"
                b"  return '$' + (cents / 100).toFixed(1);\n"
                b"}\n"
                b"module.exports = { formatCents };\n"
            )
        }
        fail_res = run_sandbox_probe(
            files,
            "javascript",
            "const assert = require('node:assert');\n"
            "const { formatCents } = require('./quote.js');\n"
            "assert.strictEqual(formatCents(250), '$2.50');\n",
            executor=self.executor,
        )
        self.assertFalse(fail_res.passed)
        self.assertNotIn("hivo_sandbox_", fail_res.stderr)
        self.assertNotIn(tempfile.gettempdir(), fail_res.stderr)

        summary = summarize_probe_failure(fail_res)
        self.assertLessEqual(len(summary), MAX_FAILURE_SUMMARY_CHARS)
        self.assertIn("AssertionError", summary)
        self.assertNotIn("node:internal/", summary)
        self.assertNotIn("hivo_sandbox_", summary)

        # Exception thrown inside staged JS file has its temp dir path replaced with <sandbox>/quote.js
        throw_res = run_sandbox_probe(
            files,
            "javascript",
            "const { formatCents } = require('./quote.js');\nformatCents(-5);\n",
            executor=self.executor,
        )
        self.assertFalse(throw_res.passed)
        self.assertIn("<sandbox>/quote.js", throw_res.stderr)
        self.assertNotIn("hivo_sandbox_", throw_res.stderr)

    def test_summarize_probe_failure_bounds_length_and_scrubs_synthetic_temp_paths(self) -> None:
        synthetic = SandboxProbeResult(
            passed=False,
            returncode=1,
            stdout="",
            stderr=(
                'File "C:\\Users\\alice\\AppData\\Local\\Temp\\tmp998877\\pkg\\mod.py", line 12, in run\n'
                'File "/tmp/hivo_sbx_abcdef12/pkg/mod.py", line 12, in run\n'
                + ("  repeated frame detail\n" * 60)
                + "ValueError: invalid schedule boundary\n"
            ),
            timed_out=False,
        )
        summary = summarize_probe_failure(synthetic)
        self.assertLessEqual(len(summary), MAX_FAILURE_SUMMARY_CHARS)
        self.assertNotIn("alice", summary)
        self.assertNotIn("hivo_sbx_abcdef12", summary)
        self.assertIn("<sandbox>/pkg/mod.py", summary)
        self.assertIn("ValueError: invalid schedule boundary", summary)

    @unittest.skipUnless(_HAS_NODE, "Node.js is required for offline JS builtin destructuring tests")
    def test_layer3_catches_undefined_destructured_node_builtins_without_false_positives(self) -> None:
        # 1. Classic qwen2.5-coder hallucination: `const { Map } = require('util')`
        bad_graph = {
            "graph.js": (
                b"const { Map } = require('util');\n"
                b"function buildGraph() { return new Map(); }\n"
                b"module.exports = { buildGraph };\n"
            )
        }
        verdict = verify_module_runtime(
            bad_graph,
            "graph.js",
            ArtifactCertificate(path="graph.js", language="javascript", exports=("buildGraph",)),
            executor=self.executor,
        )
        self.assertFalse(verdict.passed)
        self.assertEqual(
            verdict.issues,
            (
                "Broken builtin destructuring in 'graph.js': require('util').Map is undefined (use global Map or a valid export).",
            ),
        )

        # 2. Aliased destructuring on `node:util` and CLI script destructuring on `fs`
        aliased = {
            "tasks.js": (
                b"const RE = /don't {confuse}/g;\n"
                b"let { promisify, Set: UtilSet } = require('node:util');\n"
                b"module.exports = { promisify };\n"
            )
        }
        aliased_verdict = verify_module_runtime(
            aliased,
            "tasks.js",
            ArtifactCertificate(path="tasks.js", language="javascript", exports=("promisify",)),
            executor=self.executor,
        )
        self.assertFalse(aliased_verdict.passed)
        self.assertEqual(
            aliased_verdict.issues,
            (
                "Broken builtin destructuring in 'tasks.js': require('node:util').Set is undefined (use global Set or a valid export).",
            ),
        )

        bad_cli = {
            "cli.js": (
                b"const { readJsonSync } = require('fs');\n"
                b"if (process.argv.length < 3) { console.error('usage'); process.exit(2); }\n"
                b"readJsonSync(process.argv[2]);\n"
            )
        }
        cli_verdict = verify_module_runtime(
            bad_cli,
            "cli.js",
            ArtifactCertificate(path="cli.js", language="javascript"),
            is_cli=True,
            executor=self.executor,
        )
        self.assertFalse(cli_verdict.passed)
        self.assertTrue(
            any("require('fs').readJsonSync is undefined" in issue for issue in cli_verdict.issues),
            cli_verdict.issues,
        )

        # 3. Valid builtins, nested destructuring, defaults, relative requires, and comments/strings pass!
        clean_js = {
            "helper.js": b"module.exports = { localFn: () => 1 };\n",
            "valid.js": (
                b"// const { Map } = require('util');\n"
                b"const NOTE = \"const { Map } = require('util')\";\n"
                b"const { promisify, inspect } = require('node:util');\n"
                b"const { constants: { F_OK } } = require('fs');\n"
                b"const { optionalApi = null } = require('util');\n"
                b"const { localFn } = require('./helper.js');\n"
                b"module.exports = { promisify, inspect, F_OK, optionalApi, localFn };\n"
            ),
        }
        clean_verdict = verify_module_runtime(
            clean_js,
            "valid.js",
            ArtifactCertificate(
                path="valid.js",
                language="javascript",
                exports=("promisify", "inspect", "F_OK", "optionalApi", "localFn"),
            ),
            executor=self.executor,
        )
        self.assertTrue(clean_verdict.passed, clean_verdict.issues)

    def test_detect_candidate_runtime_crash_pinpoints_innermost_candidate_and_ignores_validation_errors(self) -> None:
        candidates = ("accounts.py", "journal.py", "reports.py", "graph.js", "metrics.js")

        # 1. Live Python probe: `reports.py` calls `journal.py` which hits `NameError` -> culprit is `journal.py`
        py_files = {
            "journal.py": (
                b"def post_entry(entries):\n"
                b"    return missing_helper(entries)\n"
            ),
            "reports.py": (
                b"import journal\n"
                b"def run_report():\n"
                b"    return journal.post_entry([1, 2])\n"
            ),
        }
        crash_res = run_sandbox_probe(
            py_files,
            "python",
            "import reports\nreports.run_report()\n",
            executor=self.executor,
        )
        is_crash, culprit, diag = detect_candidate_runtime_crash(crash_res.stderr, candidates)
        self.assertTrue(is_crash)
        self.assertEqual(culprit, "journal.py")
        self.assertIn("journal.py", diag)
        self.assertIn("line 2", diag)
        self.assertIn("NameError: name 'missing_helper' is not defined", diag)

        # 2. Deliberate validation `ValueError` and `TypeError("bool not allowed")` -> NOT unconditional crashes!
        val_files = {
            "accounts.py": (
                b"def parse_cents(val):\n"
                b"    if isinstance(val, bool):\n"
                b"        raise TypeError('bool is not a valid integer amount')\n"
                b"    if val < 0:\n"
                b"        raise ValueError('amount must be non-negative')\n"
                b"    return val\n"
            )
        }
        for bad_call in ("accounts.parse_cents(-5)", "accounts.parse_cents(True)"):
            val_res = run_sandbox_probe(
                val_files,
                "python",
                f"import accounts\n{bad_call}\n",
                executor=self.executor,
            )
            self.assertEqual(
                detect_candidate_runtime_crash(val_res.stderr, candidates),
                (False, None, ""),
            )

        # 3. Probe-side crash (`NameError` in `<probe>`, zero candidate frames) -> False!
        probe_bug_res = run_sandbox_probe(
            val_files,
            "python",
            "import accounts\nundefined_probe_helper()\n",
            executor=self.executor,
        )
        self.assertEqual(
            detect_candidate_runtime_crash(probe_bug_res.stderr, candidates),
            (False, None, ""),
        )

        # 4. Node.js engine crashes vs probe `[eval]` TypeError vs deliberate `new Error(...)`
        node_cand_crash = (
            "<sandbox>/graph.js:8\n"
            "  const m = new Map();\n"
            "            ^\n\n"
            "TypeError: Map is not a constructor\n"
            "    at buildTaskGraph (<sandbox>/graph.js:8:13)\n"
            "    at [eval]:3:1\n"
        )
        n_ok, n_culprit, n_diag = detect_candidate_runtime_crash(node_cand_crash, candidates)
        self.assertTrue(n_ok)
        self.assertEqual(n_culprit, "graph.js")
        self.assertIn("graph.js", n_diag)
        self.assertIn("line 8", n_diag)
        self.assertIn("TypeError: Map is not a constructor", n_diag)

        # Builtin C++ frame `Array.map (<anonymous>)` above `metrics.js` resolves innermost candidate `metrics.js`
        node_array_map_crash = (
            "TypeError: undefined is not a function\n"
            "    at Array.map (<anonymous>)\n"
            "    at computeMetrics (<sandbox>/metrics.js:14:21)\n"
            "    at [eval]:4:8\n"
        )
        m_ok, m_culprit, _ = detect_candidate_runtime_crash(node_array_map_crash, candidates)
        self.assertTrue(m_ok)
        self.assertEqual(m_culprit, "metrics.js")

        # Probe calling hallucinated export `graph.hallucinated()` at `[eval]:3:7` -> False!
        node_probe_typeerror = (
            "[eval]:3\n"
            "graph.hallucinated();\n"
            "      ^\n\n"
            "TypeError: graph.hallucinated is not a function\n"
            "    at [eval]:3:7\n"
        )
        self.assertEqual(
            detect_candidate_runtime_crash(node_probe_typeerror, candidates),
            (False, None, ""),
        )

        # Deliberate `throw new Error('Cycle detected')` in `graph.js` -> False!
        node_deliberate_err = (
            "<sandbox>/graph.js:19\n"
            "  throw new Error('Cycle detected');\n"
            "  ^\n\n"
            "Error: Cycle detected\n"
            "    at buildTaskGraph (<sandbox>/graph.js:19:9)\n"
            "    at [eval]:5:1\n"
        )
        self.assertEqual(
            detect_candidate_runtime_crash(node_deliberate_err, candidates),
            (False, None, ""),
        )

    def test_dead_zero_arg_cli_exiting_zero_with_empty_streams_fails_layer3(self) -> None:
        py_dead_cli = {
            "cli.py": (
                b"import sys\n"
                b"def main():\n"
                b"    if len(sys.argv) < 2:\n"
                b"        sys.stderr.write('Usage: cli.py <input>\\n')\n"
                b"        sys.exit(2)\n"
            )
        }
        py_verdict = verify_module_runtime(
            py_dead_cli,
            "cli.py",
            ArtifactCertificate(path="cli.py", language="python", exports=("main",)),
            is_cli=True,
            executor=self.executor,
        )
        self.assertFalse(py_verdict.passed)
        self.assertEqual(
            py_verdict.issues,
            (
                "CLI cli.py exited 0 with empty stdout and empty stderr on zero arguments; "
                "invoke the CLI entrypoint at top level and exit non-zero with an error message on "
                "stderr when required arguments are missing.",
            ),
        )

        if _HAS_NODE:
            js_dead_cli = {
                "build_cli.js": (
                    b"const build_cli = (argv = process.argv.slice(2)) => {\n"
                    b"  if (!argv.length) { process.stderr.write('missing manifest\\n'); process.exit(2); }\n"
                    b"};\n"
                    b"module.exports = build_cli;\n"
                )
            }
            js_verdict = verify_module_runtime(
                js_dead_cli,
                "build_cli.js",
                ArtifactCertificate(path="build_cli.js", language="javascript", exports=("build_cli",)),
                is_cli=True,
                executor=self.executor,
            )
            self.assertFalse(js_verdict.passed)
            self.assertEqual(
                js_verdict.issues,
                (
                    "CLI build_cli.js exited 0 with empty stdout and empty stderr on zero arguments; "
                    "invoke the CLI entrypoint at top level and exit non-zero with an error message on "
                    "stderr when required arguments are missing.",
                ),
            )

    @unittest.skipUnless(_HAS_NODE, "Node.js is required for require_commonjs_exports tests")
    def test_require_commonjs_exports_rejects_globalthis_only_and_empty_module_exports(self) -> None:
        globalthis_only_files = {
            "manifest_io.js": (
                b"function readJsonFile(filePath) { return { filePath }; }\n"
                b"globalThis.manifest_io = { readJsonFile };\n"
            )
        }
        manifest_cert = ArtifactCertificate(
            path="manifest_io.js",
            language="javascript",
            exports=("manifest_io.readJsonFile",),
            namespaces=("manifest_io",),
        )

        # Default require_commonjs_exports=False preserves browser globalThis compatibility.
        default_verdict = verify_module_runtime(
            globalthis_only_files,
            "manifest_io.js",
            manifest_cert,
            executor=self.executor,
        )
        self.assertTrue(default_verdict.passed, default_verdict.issues)

        # require_commonjs_exports=True rejects empty module.exports AND missing CommonJS export.
        cjs_verdict = verify_module_runtime(
            globalthis_only_files,
            "manifest_io.js",
            manifest_cert,
            require_commonjs_exports=True,
            executor=self.executor,
        )
        self.assertFalse(cjs_verdict.passed)
        self.assertIn(
            "CommonJS module 'manifest_io.js' left module.exports empty "
            "(assign 'module.exports = { ... }' instead of attaching only to globalThis).",
            cjs_verdict.issues,
        )
        self.assertIn(
            "Module manifest_io.js is missing declared exports: readJsonFile",
            cjs_verdict.issues,
        )

        # Partial module.exports missing an export attached only to globalThis also fails.
        partial_files = {
            "manifest_io.js": (
                b"function readJsonFile(filePath) { return { filePath }; }\n"
                b"function writeJsonFile(filePath, data) { return true; }\n"
                b"globalThis.manifest_io = { readJsonFile };\n"
                b"module.exports = { writeJsonFile };\n"
            )
        }
        partial_cert = ArtifactCertificate(
            path="manifest_io.js",
            language="javascript",
            exports=("manifest_io.readJsonFile", "writeJsonFile"),
            namespaces=("manifest_io",),
        )
        partial_verdict = verify_module_runtime(
            partial_files,
            "manifest_io.js",
            partial_cert,
            require_commonjs_exports=True,
            executor=self.executor,
        )
        self.assertFalse(partial_verdict.passed)
        self.assertEqual(
            partial_verdict.issues,
            ("Module manifest_io.js is missing declared exports: readJsonFile",),
        )

        # Valid CommonJS module passes cleanly.
        valid_cjs_files = {
            "manifest_io.js": (
                b"function readJsonFile(filePath) { return { filePath }; }\n"
                b"module.exports = { readJsonFile };\n"
            )
        }
        valid_verdict = verify_module_runtime(
            valid_cjs_files,
            "manifest_io.js",
            ArtifactCertificate(
                path="manifest_io.js",
                language="javascript",
                exports=("readJsonFile",),
            ),
            require_commonjs_exports=True,
            executor=self.executor,
        )
        self.assertTrue(valid_verdict.passed, valid_verdict.issues)

    def test_pytest_shim_works_in_run_sandbox_probe_only_and_not_verify_module_runtime(self) -> None:
        ledger_files = {
            "accounts.py": (
                b"def credit_account(balance: int, cents: int) -> int:\n"
                b"    if isinstance(cents, bool) or cents <= 0:\n"
                b"        raise ValueError('cents must be positive integer')\n"
                b"    return balance + cents\n\n"
                b"def ratio(a: float, b: float) -> float:\n"
                b"    return a / b\n\n"
                b"def broken_helper():\n"
                b"    return missing_symbol_inside_candidate()\n"
            )
        }

        # 1a. Probe using `pytest.raises` and `pytest.approx` WITHOUT `import pytest` succeeds!
        no_import_probe = (
            "from accounts import credit_account, ratio\n"
            "with pytest.raises(ValueError, match='positive integer') as exc_info:\n"
            "    credit_account(1000, -50)\n"
            "assert 'positive' in str(exc_info.value)\n"
            "with pytest.raises((ValueError, TypeError)):\n"
            "    credit_account(1000, True)\n"
            "assert ratio(1.0, 3.0) == pytest.approx(0.3333333, rel=1e-6)\n"
            "assert {'r': 0.1 + 0.2} == pytest.approx({'r': 0.3})\n"
            "assert [0.1 + 0.2, 2.0] == pytest.approx([0.3, 2.0], abs=1e-9)\n"
        )
        res_no_import = run_sandbox_probe(
            ledger_files, "python", no_import_probe, executor=self.executor
        )
        self.assertTrue(res_no_import.passed, res_no_import.stderr)

        # 1b. Probe WITH `import pytest` and `def test_...():` function wrapper also succeeds!
        with_import_probe = (
            "import pytest\n"
            "from accounts import credit_account\n"
            "def test_rejects_zero():\n"
            "    with pytest.raises(ValueError):\n"
            "        credit_account(1000, 0)\n"
        )
        res_with_import = run_sandbox_probe(
            ledger_files, "python", with_import_probe, executor=self.executor
        )
        self.assertTrue(res_with_import.passed, res_with_import.stderr)

        # 1c. When expected exception is NOT raised, `pytest.raises` fails with AssertionError (not self-error).
        did_not_raise_res = run_sandbox_probe(
            ledger_files,
            "python",
            "from accounts import credit_account\nwith pytest.raises(ValueError):\n    credit_account(1000, 250)\n",
            executor=self.executor,
        )
        self.assertFalse(did_not_raise_res.passed)
        self.assertIn("AssertionError: DID NOT RAISE", did_not_raise_res.stderr)
        self.assertFalse(is_probe_self_error(did_not_raise_res, ("accounts.py",)))

        # 1d. Candidate NameError inside `with pytest.raises(ValueError):` still propagates candidate crash!
        cand_crash_in_raises = run_sandbox_probe(
            ledger_files,
            "python",
            "from accounts import broken_helper\nwith pytest.raises(ValueError):\n    broken_helper()\n",
            executor=self.executor,
        )
        self.assertFalse(cand_crash_in_raises.passed)
        is_crash, culprit, _ = detect_candidate_runtime_crash(
            cand_crash_in_raises.stderr, ("accounts.py",)
        )
        self.assertTrue(is_crash)
        self.assertEqual(culprit, "accounts.py")

        # 2. DockerSandboxExecutor path in run_sandbox_probe ALSO wraps Python probes with the pytest shim!
        docker_exec = DockerSandboxExecutor()
        fake_docker_out = json.dumps(
            {"returncode": 0, "stdout": "", "stderr": "", "timed_out": False, "error": None}
        ).encode("utf-8")
        with patch("hivo.hybrid.sandbox_verifier.subprocess.run") as mock_docker_run:
            mock_docker_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=fake_docker_out, stderr=b""
            )
            docker_probe_res = run_sandbox_probe(
                ledger_files, "python", no_import_probe, executor=docker_exec
            )
            self.assertTrue(docker_probe_res.passed)
            docker_payload = json.loads(mock_docker_run.call_args.kwargs["input"].decode("utf-8"))
            wrapped_docker_script = docker_payload["script"]

        with tempfile.TemporaryDirectory(prefix="hivo_docker_wrap_") as tmp_d:
            (Path(tmp_d) / "accounts.py").write_bytes(ledger_files["accounts.py"])
            isolated_proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", wrapped_docker_script],
                cwd=tmp_d,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(isolated_proc.returncode, 0, isolated_proc.stderr)

        # 3. CRITICAL: verify_module_runtime MUST NOT inject pytest so candidate modules cannot depend on pytest!
        pytest_dependent_candidate = {
            "bad_cand.py": (
                b"import pytest\n"
                b"def compute(x: int) -> int:\n"
                b"    return x + 1\n"
            )
        }
        l3_verdict = verify_module_runtime(
            pytest_dependent_candidate,
            "bad_cand.py",
            ArtifactCertificate(path="bad_cand.py", language="python", exports=("compute",)),
            executor=self.executor,
        )
        self.assertFalse(l3_verdict.passed)
        self.assertTrue(
            any("No module named 'pytest'" in issue for issue in l3_verdict.issues),
            l3_verdict.issues,
        )

    def test_is_probe_self_error_distinguishes_probe_script_bugs_from_assertions_and_candidate_errors(self) -> None:
        files = {
            "accounts.py": (
                b"def create_account(code: str) -> dict:\n"
                b"    return {'code': code}\n\n"
                b"def crash_name_error():\n"
                b"    return undeclared_candidate_symbol()\n"
            ),
            "broken_syntax.py": b"def broken(:\n    pass\n",
            "bad_ext_import.py": b"import nonexistent_third_party_xyz\n",
        }
        cands = ("accounts.py", "broken_syntax.py", "bad_ext_import.py", "planner.js")

        # True: <probe> NameError, <probe> SyntaxError, <probe> external ModuleNotFoundError
        probe_name_err = run_sandbox_probe(
            files, "python", "import accounts\nundefined_probe_helper()\n", executor=self.executor
        )
        self.assertTrue(is_probe_self_error(probe_name_err, cands))

        probe_syntax_err = run_sandbox_probe(
            files, "python", "import accounts\nif x === 1:\n    pass\n", executor=self.executor
        )
        self.assertTrue(is_probe_self_error(probe_syntax_err, cands))

        probe_ext_mod_err = run_sandbox_probe(
            files, "python", "import nonexistent_third_party_xyz\n", executor=self.executor
        )
        self.assertTrue(is_probe_self_error(probe_ext_mod_err, cands))

        # False: <probe> AssertionError, ImportError on candidate symbol, ModuleNotFoundError matching candidate stem
        probe_assert_err = run_sandbox_probe(
            files,
            "python",
            "from accounts import create_account\nassert create_account('1000') == {}\n",
            executor=self.executor,
        )
        self.assertFalse(is_probe_self_error(probe_assert_err, cands))

        probe_import_sym_err = run_sandbox_probe(
            files,
            "python",
            "from accounts import missing_export_fn\n",
            executor=self.executor,
        )
        self.assertFalse(is_probe_self_error(probe_import_sym_err, cands))

        probe_cand_stem_missing = run_sandbox_probe(
            {},
            "python",
            "import accounts\n",
            executor=self.executor,
        )
        self.assertFalse(is_probe_self_error(probe_cand_stem_missing, cands))

        # False: Candidate NameError, candidate SyntaxError, candidate external ModuleNotFoundError, passed, timed_out
        cand_name_err = run_sandbox_probe(
            files,
            "python",
            "from accounts import crash_name_error\ncrash_name_error()\n",
            executor=self.executor,
        )
        self.assertFalse(is_probe_self_error(cand_name_err, cands))

        cand_syntax_err = run_sandbox_probe(
            files, "python", "import broken_syntax\n", executor=self.executor
        )
        self.assertFalse(is_probe_self_error(cand_syntax_err, cands))

        cand_ext_mod_err = run_sandbox_probe(
            files, "python", "import bad_ext_import\n", executor=self.executor
        )
        self.assertFalse(is_probe_self_error(cand_ext_mod_err, cands))

        pass_res = SandboxProbeResult(passed=True, returncode=0, stdout="", stderr="")
        timeout_res = SandboxProbeResult(
            passed=False, returncode=-1, stdout="", stderr="NameError: x", timed_out=True
        )
        self.assertFalse(is_probe_self_error(pass_res, cands))
        self.assertFalse(is_probe_self_error(timeout_res, cands))

        if _HAS_NODE:
            js_files = {
                "planner.js": (
                    b"function plan() { return [1]; }\n"
                    b"function crashRef() { return missingCandRef; }\n"
                    b"module.exports = { plan, crashRef };\n"
                ),
                "bad_js_syntax.js": b"function bad( {\n",
            }
            js_cands = ("planner.js", "bad_js_syntax.js")

            js_probe_ref = run_sandbox_probe(
                js_files,
                "javascript",
                "const { plan } = require('./planner.js');\nundeclaredProbeFn(plan());\n",
                executor=self.executor,
            )
            self.assertTrue(is_probe_self_error(js_probe_ref, js_cands))

            js_probe_syn = run_sandbox_probe(
                js_files, "javascript", "const x = ;\n", executor=self.executor
            )
            self.assertTrue(is_probe_self_error(js_probe_syn, js_cands))

            js_probe_assert = run_sandbox_probe(
                js_files,
                "javascript",
                "const assert = require('node:assert/strict');\nassert.equal(1, 2);\n",
                executor=self.executor,
            )
            self.assertFalse(is_probe_self_error(js_probe_assert, js_cands))

            js_cand_ref = run_sandbox_probe(
                js_files,
                "javascript",
                "const { crashRef } = require('./planner.js');\ncrashRef();\n",
                executor=self.executor,
            )
            self.assertFalse(is_probe_self_error(js_cand_ref, js_cands))

            js_cand_syn = run_sandbox_probe(
                js_files,
                "javascript",
                "require('./bad_js_syntax.js');\n",
                executor=self.executor,
            )
            self.assertFalse(is_probe_self_error(js_cand_syn, js_cands))


if __name__ == "__main__":
    unittest.main()
