"""Offline HTTP and runtime checks for the OrchCode Studio bridge."""

import ast
from collections import deque
from contextlib import contextmanager, redirect_stderr
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from importlib.util import resolve_name
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, MagicMock, call, patch
from uuid import uuid4

from hivo.desktop import web_verifier
from hivo.desktop.http_server import _Handler, create_server
from hivo.desktop.intake_router import IntakeRouter
from hivo.desktop.process_supervisor import ManagedServiceProcess
from hivo.desktop.protocol import VerificationCheckRecord
from hivo.desktop.python_verifier import CliCase, PythonBehavioralVerifier, PythonBehaviorSpec
from hivo.desktop.runtime_service import MiniHivoDesktopService, ServiceError, _VisibleText
from hivo.desktop.web_verifier import WebBehavioralVerifier
from hivo.hybrid.local_swarm import run_local_swarm
from hivo.hybrid.sandbox_verifier import LocalSubprocessSandboxExecutor
from hivo.providers import ModelResponse


@contextmanager
def _serve(server):
    with server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(3)


def _remove_fixture(root):
    if os.name == "nt":
        for item in (root / "workspace" / ".git" / "objects").rglob("*"):
            if item.is_file():
                item.chmod(stat.S_IREAD | stat.S_IWRITE)
    shutil.rmtree(root)


class OrchCodeBridgeTests(unittest.TestCase):
    def setUp(self):
        self.base = Path.cwd().resolve() / f".desktop-orchcode-{uuid4().hex}"
        self.workspace = self.base / "workspace"
        self.workspace.mkdir(parents=True)
        self.addCleanup(_remove_fixture, self.base)
        self.enterContext(patch.object(tempfile, "tempdir", str(self.base)))
        self.enterContext(patch.dict(os.environ, {
            "HIVO_CLOUD_PRESET": "openai", "HIVO_CLOUD_BASE_URL": "", "OPENAI_BASE_URL": "",
            "HIVO_CLOUD_API_KEY": "", "OPENAI_API_KEY": "", "OLLAMA_BASE_URL": "",
            "HIVO_WORKER_MODEL": "", "OLLAMA_MODEL": "", "HIVO_STUDIO_ALLOW_TEST_RUNS": "",
        }))

    @contextmanager
    def _studio(self, **kwargs):
        with MiniHivoDesktopService(self.base / "appdata", **kwargs) as service, _serve(create_server(service)) as self.server:
            yield service, self._register(self.workspace)

    def _request(self, method, path, body=None, *, auth=True, raw=False):
        headers = {"X-Hivo-Auth-Token": self.server.auth_token} if auth else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=20)
        try:
            conn.request(method, path, body=None if body is None else json.dumps(body).encode(), headers=headers)
            with conn.getresponse() as response:
                data = response.read()
                return response.status, data if raw else json.loads(data), response.headers
        finally:
            conn.close()

    def _register(self, workspace):
        code, result, _ = self._request("POST", "/api/workspaces", {"path": str(workspace)})
        self.assertEqual(code, 200, result)
        return result["workspace_id"]

    def _git(self, *args):
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
        return subprocess.run(
            ["git", "--no-pager", "-c", "user.name=Studio Test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args], cwd=self.workspace,
            env=env, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=8,
        ).stdout

    def _repo(self):
        self._git("init", "-b", "studio")
        tracked = self.workspace / "tracked.txt"
        tracked.write_bytes(b"first\n")
        self._git("add", "--", "tracked.txt")
        self._git("commit", "-m", "Fixture")
        return tracked

    def _workspace_bytes(self):
        return {p.relative_to(self.workspace): p.read_bytes() for p in self.workspace.rglob("*") if p.is_file()}

    def test_static_icons_are_exact_root_assets(self):
        dist = self.base / "dist"
        (dist / "assets").mkdir(parents=True)
        (dist / "hivo-icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (dist / "hivo-icon.ico").write_bytes(b"\x00\x00\x01\x00")
        (dist / "secret.txt").write_bytes(b"not public")
        with self._studio(), patch("hivo.desktop.http_server._STUDIO_DIST", dist):
            for ext, mime in (("png", "image/png"), ("ico", "image/")):
                with self.subTest(ext=ext):
                    code, body, headers = self._request("GET", f"/hivo-icon.{ext}", auth=False, raw=True)
                    self.assertEqual((code, body), (200, (dist / f"hivo-icon.{ext}").read_bytes()))
                    self.assertTrue(headers["Content-Type"].startswith(mime))
                    self.assertEqual(headers["X-Frame-Options"], "DENY")
            for path in ("/secret.txt", "/hivo-icon.png.bak", "/../hivo-icon.png", "/assets/%2e%2e/hivo-icon.png"):
                with self.subTest(path=path):
                    self.assertEqual(self._request("GET", path, auth=False)[0], 404)
            (dist / "hivo-icon.png").unlink()
            (dist / "hivo-icon.png").mkdir()
            self.assertEqual(self._request("GET", "/hivo-icon.png", auth=False)[0], 404)

    def test_git_routes_report_changes_and_workspace_boundaries(self):
        tracked = self._repo()
        tracked.write_bytes(b"first\nAuthorization: Bearer fixture-private-value\n")
        (self.workspace / "notes with space.txt").write_bytes(b"untracked")
        non_repo = self.base / "non-repo"
        non_repo.mkdir()
        with self._studio() as (_, wid):
            prefix = f"/api/workspaces/{wid}"
            self.assertEqual(self._request("GET", prefix + "/git-status", auth=False)[0], 401)
            code, status, _ = self._request("GET", prefix + "/git-status")
            self.assertEqual(code, 200, status)
            self.assertEqual((status["is_repo"], status["branch"]), (True, "studio"))
            self.assertEqual(set(status["changed_files"]), {"tracked.txt", "notes with space.txt"})
            code, diff, _ = self._request("GET", prefix + "/git-diff")
            self.assertEqual((code, diff["is_repo"], diff["truncated"]), (200, True, False))
            self.assertIn("+Authorization: [REDACTED]", diff["diff"])
            self.assertNotIn("fixture-private-value", diff["diff"])
            self.assertNotIn("notes with space.txt", diff["diff"])

            self._git("checkout", "--detach")
            sha = self._git("rev-parse", "--short", "HEAD").decode().strip()
            self.assertEqual(self._request("GET", prefix + "/git-status")[1]["branch"], sha)

            missing = self._register(non_repo)
            other = f"/api/workspaces/{missing}"
            code, status, _ = self._request("GET", other + "/git-status")
            self.assertEqual((code, status), (200, {"is_repo": False, "branch": None,
                "status_text": "Not a git repository.", "changed_files": []}))
            code, diff, _ = self._request("GET", other + "/git-diff")
            self.assertEqual((code, diff), (200, {"is_repo": False, "diff": "", "truncated": False}))
            non_repo.rmdir()
            for action in ("git-status", "git-diff"):
                self.assertEqual(self._request("GET", f"{other}/{action}")[0], 409)
                self.assertEqual(self._request("GET", f"/api/workspaces/unknown/{action}")[0], 404)

    def test_git_inspection_handles_renames_and_disables_repository_filters(self):
        tracked = self._repo()
        renamed = "renamed file.txt"
        self._git("mv", "--", tracked.name, renamed)
        (self.workspace / renamed).write_bytes(b"first\nread-only diff\n")
        (self.workspace / ".gitattributes").write_text("*.txt filter=bridge\n", encoding="utf-8")
        self._git("config", "filter.bridge.clean", "nonexistent-inspection-test-filter")
        self._git("config", "filter.bridge.required", "true")
        before = self._workspace_bytes()
        with self._studio() as (_, wid), patch.dict(os.environ, {"GIT_DIR": str(self.base / "not-the-workspace")}):
            endpoint = f"/api/workspaces/{wid}"
            code, status, _ = self._request("GET", endpoint + "/git-status")
            self.assertEqual(code, 200, status)
            self.assertEqual(set(status["changed_files"]), {".gitattributes", renamed})
            self.assertIn(f"{tracked.name} -> {renamed}", status["status_text"])
            code, diff, _ = self._request("GET", endpoint + "/git-diff")
            self.assertEqual(code, 200, diff)
            self.assertIn("+read-only diff", diff["diff"])
            with patch("hivo.desktop.runtime_service._inspection_executable", side_effect=FileNotFoundError):
                for action in ("git-status", "git-diff"):
                    code, response, _ = self._request("GET", f"{endpoint}/{action}")
                    self.assertEqual((code, response["is_repo"]), (200, False))
        self.assertEqual(self._workspace_bytes(), before)

    def test_git_status_diff_and_terminal_omit_protected_file_changes(self):
        tracked = self._repo()
        protected = (".env", "private files/.ENV.local", ".ssh/config", "private.PEM")
        for path in (*protected, ".env.example"):
            target = self.workspace / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"first\n")
        self._git("add", "-f", "--", *protected, ".env.example")
        self._git("commit", "-m", "Add mixed workspace fixture")
        for path in protected:
            (self.workspace / path).write_bytes(b"fixture-confidential-content-committed\n")
        tracked.write_bytes(b"public committed change\n")
        self._git("add", "--", *protected, tracked.name)
        self._git("commit", "-m", "Update mixed workspace fixture")
        for path in protected:
            (self.workspace / path).write_bytes(b"fixture-confidential-content-working\n")
        tracked.write_bytes(b"public working-tree change\n")
        (self.workspace / ".env.example").write_bytes(b"public environment template\n")
        self._git("config", "diff.noprefix", "true")
        self._git("config", "color.diff", "always")

        with self._studio() as (_, wid):
            prefix = f"/api/workspaces/{wid}"
            code, status, _ = self._request("GET", prefix + "/git-status")
            self.assertEqual(code, 200, status)
            self.assertEqual(set(status["changed_files"]), {tracked.name, ".env.example"})
            for path in protected:
                self.assertNotIn(f" {path}\n", status["status_text"] + "\n")

            code, diff, _ = self._request("GET", prefix + "/git-diff")
            self.assertEqual((code, diff["truncated"]), (200, False))
            self.assertIn("+public working-tree change", diff["diff"])
            self.assertIn("+public environment template", diff["diff"])
            self.assertNotIn("fixture-confidential-content", diff["diff"])
            self.assertNotIn("a/.env b/.env", diff["diff"])
            for path in protected[1:]:
                self.assertNotIn(path, diff["diff"])

            for command, expected in (
                ("git diff", "public working-tree change"),
                ("git show HEAD", "public committed change"),
                ("git log -1 -p", "public committed change"),
                ("git log -1 --graph -p", "public committed change"),
            ):
                with self.subTest(command=command):
                    code, result, _ = self._request("POST", prefix + "/command", {"command": command})
                    self.assertEqual((code, result["status"], result["exit_code"]), (200, "completed", 0))
                    self.assertIn(expected, result["stdout"])
                    self.assertNotIn("fixture-confidential-content", result["stdout"])
                    self.assertNotIn("a/.env b/.env", result["stdout"])
                    for path in protected[1:]:
                        self.assertNotIn(path, result["stdout"])
            for command in ("git show HEAD:.env", "git diff -- .env", "git show HEAD -- .ssh", "git diff -- private.PEM"):
                with self.subTest(command=command):
                    code, result, _ = self._request("POST", prefix + "/command", {"command": command})
                    self.assertEqual((code, result["status"], result["stdout"], result["stderr"]), (200, "blocked", "", ""))

    def test_git_status_and_staged_diff_omit_both_sides_of_protected_rename(self):
        self._repo()
        source, destination = ".env.local", "renamed public file.txt"
        (self.workspace / source).write_bytes(b"fixture-confidential-content\n")
        self._git("add", "-f", "--", source)
        self._git("commit", "-m", "Add rename fixture")
        self._git("mv", "--", source, destination)
        (self.workspace / "tracked.txt").write_bytes(b"public staged change\n")
        self._git("add", "--", "tracked.txt")

        with self._studio() as (_, wid):
            prefix = f"/api/workspaces/{wid}"
            code, status, _ = self._request("GET", prefix + "/git-status")
            self.assertEqual((code, status["changed_files"]), (200, ["tracked.txt"]))
            self.assertNotIn(destination, status["status_text"])
            code, result, _ = self._request("POST", prefix + "/command", {"command": "git diff --cached"})
            self.assertEqual((code, result["status"]), (200, "completed"))
            self.assertIn("+public staged change", result["stdout"])
            for path in (source, destination):
                self.assertNotIn(path, result["stdout"])

    def test_git_diff_and_terminal_output_are_bounded(self):
        tracked = self._repo()
        tracked.write_bytes(("first\n" + "\u00e9" * 50_000 + "\nend-of-large-diff\n").encode())
        with self._studio() as (_, wid):
            prefix = f"/api/workspaces/{wid}"
            code, diff, _ = self._request("GET", prefix + "/git-diff")
            self.assertEqual(code, 200, diff)
            self.assertTrue(diff["truncated"])
            self.assertIn("diff --git a/tracked.txt b/tracked.txt", diff["diff"])
            self.assertNotIn("end-of-large-diff", diff["diff"])
            self.assertNotIn("\ufffd", diff["diff"])
            self.assertLessEqual(len(diff["diff"].encode()), 64 * 1024)
            code, result, _ = self._request("POST", prefix + "/command", {"command": "git diff"})
            self.assertEqual((code, result["status"], result["exit_code"]), (200, "completed", 0))
            self.assertIn("diff --git", result["stdout"])
            self.assertLessEqual(len(result["stdout"].encode()), 32 * 1024)
            self.assertNotIn("end-of-large-diff", result["stdout"])

    def test_terminal_blocks_writes_and_compiles_without_bytecode(self):
        self._repo()
        (self.workspace / "valid file.py").write_bytes(b"raise RuntimeError('Compiling must not execute this.')\n")
        (self.workspace / "bad.py").write_bytes(b"if :\n")
        (self.base / "outside.py").write_bytes(b"pass\n")
        before = self._workspace_bytes()
        index_time = (self.workspace / ".git" / "index").stat().st_mtime_ns
        with self._studio() as (_, wid):
            endpoint = f"/api/workspaces/{wid}/command"

            def command(text, **extra):
                code, result, _ = self._request("POST", endpoint, {"command": text, **extra})
                self.assertEqual(code, 200, result)
                self.assertEqual(result["cwd"], str(self.workspace))
                return result

            status = command("git status --short")
            self.assertEqual((status["status"], status["risk"], status["exit_code"]), ("completed", "safe", 0))
            self.assertIn("bad.py", status["stdout"])
            for text in ("git branch --list", "git log -1 --oneline", "git show HEAD", "python -V",
                         'python -m py_compile "valid file.py"'):
                with self.subTest(text=text):
                    result = command(text)
                    self.assertEqual((result["status"], result["exit_code"]), ("completed", 0), result)
            result = command("python -m py_compile bad.py")
            self.assertEqual((result["status"], result["exit_code"]), ("failed", 1))
            self.assertIn("bad.py", result["stderr"])
            for text in ("git commit -m no", "rm -rf .", "git status && echo pwned", 'python -c "print(1)"',
                         "git branch new-branch", "git diff --output=out.txt", "git show --ext-diff HEAD",
                         "git diff -- ../outside.py", "python -m py_compile ../outside.py", "python -m unittest"):
                with self.subTest(text=text):
                    result = command(text, safety_settings={"allowTestRuns": True})
                    self.assertEqual((result["status"], result["risk"], result["exit_code"]), ("blocked", "dangerous", None))
                    self.assertEqual((result["stdout"], result["stderr"]), ("", ""))
                    self.assertIn("Mini Hivo single-authority policy", result["message"])
            for invalid in (None, " ", "x" * 501):
                self.assertEqual(self._request("POST", endpoint, {"command": invalid})[0], 400)
        self.assertEqual(self._workspace_bytes(), before)
        self.assertEqual((self.workspace / ".git" / "index").stat().st_mtime_ns, index_time)

    def test_opted_in_unittest_is_fenced_to_a_read_only_staged_copy(self):
        (self.workspace / "test_checks.py").write_bytes(b"# controlled fixture\n")
        (self.workspace / ".env").write_bytes(b"TEST_ONLY_PRIVATE=example\n")
        before = self._workspace_bytes()
        staged = []

        def run(argv, cwd, env, deadline, limit):
            self.assertEqual(cwd, self.workspace)
            self.assertNotIn("HIVO_CLOUD_API_KEY", env)
            self.assertIn("--network=none", argv)
            self.assertIn("--read-only", argv)
            self.assertIn("--pull=never", argv)
            self.assertEqual(argv[-3:], ["-m", "unittest", "test_checks.py"])
            mount = argv[argv.index("--mount") + 1]
            self.assertTrue(mount.endswith(",target=/workspace,readonly"))
            stage = Path(mount.split(",")[1].removeprefix("source="))
            self.assertTrue(stage.is_relative_to(self.base / "appdata"))
            self.assertEqual((stage / "test_checks.py").read_bytes(), before[Path("test_checks.py")])
            self.assertFalse((stage / ".env").exists())
            staged.append(stage)
            return subprocess.CompletedProcess(argv, 0, b"", b"OK\n")

        with (
            self._studio(safety_settings={"allowTestRuns": True}) as (_, wid),
            patch("hivo.desktop.runtime_service._inspection_executable", return_value="docker"),
            patch("hivo.desktop.runtime_service._capture_inspection", side_effect=run) as capture,
        ):
            for unsafe in ("python -m unittest discover -s ../", "python -m unittest discover -t", "python -m unittest -c"):
                code, result, _ = self._request("POST", f"/api/workspaces/{wid}/command", {"command": unsafe})
                self.assertEqual((code, result["status"]), (200, "blocked"))
            capture.assert_not_called()
            code, result, _ = self._request("POST", f"/api/workspaces/{wid}/command", {"command": "python -m unittest test_checks.py"})
            self.assertEqual((code, result["status"], result["stderr"]), (200, "completed", "OK\n"), result)
            capture.assert_called_once()
        self.assertFalse(staged[0].exists())
        self.assertEqual(self._workspace_bytes(), before)

    def test_model_discovery_normalizes_ollama_and_refuses_redirects(self):
        hits = []

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                hits.append(self.path)
                if self.path == "/api/tags":
                    payload = json.dumps({"models": [{"name": "fixture-coder:test"}, {"name": "nomic-embed-text:latest"}]}).encode()
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(302)
                    self.send_header("Location", "/must-not-follow")
                    self.end_headers()

        with self._studio() as (service, _), _serve(ThreadingHTTPServer(("127.0.0.1", 0), Provider)) as provider:
            before = service.get_provider_settings()
            base = f"http://localhost:{provider.server_port}"
            endpoint = "/api/settings/models"
            code, result, _ = self._request("POST", endpoint, {"baseUrl": base, "selectedModel": "missing"})
            self.assertEqual(code, 200, result)
            self.assertEqual((result["valid"], result["base_url"], result["error"]), (True, base.replace("localhost", "127.0.0.1"), None))
            self.assertEqual(result["models"], [{"id": "fixture-coder:test", "name": "fixture-coder:test",
                                                "provider_id": "ollama", "is_local": True, "supports_tools": True}])
            code, result, _ = self._request("POST", endpoint, {"providerType": "ollama", "baseUrl": base + "/redirect"})
            self.assertEqual((code, result["valid"], result["models"]), (200, False, []))
            for url in ("http://example.invalid:11434", "https://127.0.0.1:11434", "http://localhost@example.invalid:11434"):
                with self.subTest(url=url):
                    self.assertEqual(self._request("POST", endpoint, {"base_url": url})[0], 400)
            self.assertEqual(hits, ["/api/tags", "/redirect/api/tags"])
            self.assertEqual(service.get_provider_settings(), before)

    def test_cloud_discovery_uses_endpoint_scoped_secrets_and_redacts_errors(self):
        requests = []
        secret = "fixture-provider-credential"

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                requests.append((self.path, self.headers.get("Authorization")))
                if self.path == "/v1/models":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"data":[{"id":"fixture-model"}]}')
                else:
                    self.send_response(401, secret)
                    self.end_headers()

        with self._studio() as (service, _), _serve(ThreadingHTTPServer(("127.0.0.1", 0), Provider)) as provider:
            base = f"http://127.0.0.1:{provider.server_port}"
            service.set_provider_settings({"cloud_preset": "openai", "cloud_planner": {"base_url": base + "/v1", "api_key": secret}})
            before = service.get_provider_settings()
            endpoint = "/api/settings/models"
            options = {"provider_type": "openai_compatible", "preset": "openai"}
            code, result, _ = self._request("POST", endpoint, {**options, "base_url": base})
            self.assertEqual(code, 200, result)
            self.assertEqual((result["valid"], result["models"][0]["id"]), (True, "fixture-model"))
            code, result, _ = self._request("POST", endpoint, {**options, "base_url": base + "/openai/v1"})
            self.assertEqual((code, result["valid"], result["models"]), (200, False, []))
            self.assertNotIn(secret, json.dumps(result))
            code, result, _ = self._request("POST", endpoint, {"providerType": "openai_compatible",
                "baseUrl": base + "/openai/v1", "apiKey": secret})
            self.assertEqual((code, result["valid"], result["models"]), (200, False, []))
            self.assertNotIn(secret, json.dumps(result))
            self.assertEqual(requests, [("/v1/models", f"Bearer {secret}"), ("/openai/v1/models", None),
                                        ("/openai/v1/models", f"Bearer {secret}")])
            for url in ("http://example.invalid", base + "/v1?secret=yes", base + "/v1#fragment"):
                self.assertEqual(self._request("POST", endpoint, {**options, "base_url": url})[0], 400)
            self.assertEqual(service.get_provider_settings(), before)

    def test_cloud_model_discovery_resolves_versioned_paths_and_preset_environment_key(self):
        secret = "fixture-gemini-environment-key"
        base = "https://generativelanguage.googleapis.com/v1beta/openai"
        options = {"provider_type": "openai_compatible"}
        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": secret}),
            self._studio() as (service, _),
            patch.object(service, "_probe", return_value={"data": [{"id": "fixture-model", "name": "Fixture Model"}]}) as probe,
        ):
            settings = service.set_provider_settings({"cloud_preset": "gemini"})
            self.assertTrue(settings["cloud_planner"]["configured"])
            endpoint = "/api/settings/models"
            code, result, _ = self._request("POST", endpoint, options)
            self.assertEqual((code, result["valid"]), (200, True))
            self.assertEqual([(model["id"], model["name"]) for model in result["models"]], [("fixture-model", "Fixture Model")])
            probe.assert_called_once_with(base + "/models", {"Authorization": f"Bearer {secret}"}, timeout=6)
            self.assertNotIn(secret, json.dumps(result))

            host = "https://generativelanguage.googleapis.com"
            for url, models in (
                (host, host + "/v1/models"),
                (host + "/api/", host + "/api/v1/models"),
                (host + "/api/v3", host + "/api/v3/models"),
                (host + "/v1", host + "/v1/models"),
            ):
                with self.subTest(url=url):
                    probe.reset_mock()
                    self.assertEqual(self._request("POST", endpoint, {**options, "base_url": url})[0], 200)
                    probe.assert_called_once_with(models, None, timeout=6)
            probe.reset_mock()
            self.assertEqual(self._request("POST", endpoint, {**options, "base_url": base, "preset": "openai"})[0], 200)
            probe.assert_called_once_with(base + "/models", None, timeout=6)

    def test_hybrid_worker_keeps_its_scope_when_finishing_without_target_metadata(self):
        run = SimpleNamespace(run_id="run_fixture", state={"active_agents": {}}, dispatch=0)
        with (
            self._studio() as (service, _),
            patch.object(service, "_save"),
            patch.object(service, "_run_event") as emit,
        ):
            service._runner_event(run, "worker_started", {"dispatch_index": 1, "target_files": ["calc.py", "test_calc.py"]})
            service._runner_event(run, "worker_finished", {"dispatch_index": 1, "status": "cancelled", "modified_files": []})
            events = [payload for (_, kind, payload), _ in emit.call_args_list
                      if kind == "agent.status" and payload["agent_id"] == "worker:1"]
            self.assertEqual([row["status"] for row in events], ["active", "cancelled"])
            self.assertEqual(events[-1], run.state["active_agents"]["worker:1"])
            for row in events:
                self.assertEqual((row["parent_id"], row["depth"], row["kind"], row["target_files"]),
                                 ("orchestrator", 1, "worker", ["calc.py", "test_calc.py"]))

    def test_swarm_emits_live_nested_nodes_and_recovers_from_a_catch(self):
        source = b"def double(value):\n    return value * 2\n"
        replies = deque([
            json.dumps({"browser_entry": None, "modules": [
                {"path": "calc.py", "responsibility": "Double an integer.", "deps": [], "is_cli": False},
            ]}),
            "- Export double(value) returning its input doubled.",
            "```python\ndef double(value)\n    return value * 2\n```",
            f"```python\n{source.decode()}```",
            "```python\nfrom calc import double\nassert double(-3) == -6\n```",
            "```python\nfrom calc import double\nassert double(0) == 0\n```",
        ])
        started, release = threading.Event(), threading.Event()
        caught_events = []

        class Worker:
            def chat_stream(self, messages, *, on_text_delta, **kwargs):
                if not started.is_set():
                    started.set()
                    if not release.wait(5):
                        raise TimeoutError("Test did not release the planner.")
                reply = replies.popleft()
                on_text_delta(reply)
                return ModelResponse(content=reply, finish_reason="stop")

        def swarm(*args, **kwargs):
            forward = kwargs.pop("event_callback")

            def capture(event, data):
                caught_events.append((event, data))
                forward(event, data)
                if event == "stage_started" and data["node_id"].startswith("swarm:worker:"):
                    raise RuntimeError("An observer failure must not stop synthesis.")

            return run_local_swarm(*args, **kwargs, event_callback=capture)

        def verify(root, paths, _message):
            namespace = {}
            exec(compile((root / "calc.py").read_bytes(), "calc.py", "exec"), namespace)
            status = "verified_passed" if namespace["double"](-7) == -14 else "verified_failed"
            return VerificationCheckRecord("bridge_python", "python_behavior", "Check calc.py", status, "Checked double.", None, paths)

        with self._studio(worker_client_factory=Worker, sandbox_executor=LocalSubprocessSandboxExecutor(python_executable=sys.executable),
                          python_verifier=verify) as (service, wid), patch("hivo.desktop.runtime_service.run_local_swarm", side_effect=swarm):
            sid = service.create_session(wid, "OrchCode")["session_id"]
            service.submit_turn(sid, {"message": "Build calc.py with double(value) returning twice its input.",
                                      "mode": "swarm", "client_message_id": "bridge"})
            try:
                self.assertTrue(started.wait(5))
                agents = {node["agent_id"]: node for node in service.get_session(sid)["active_agents"]}
                self.assertEqual(agents["swarm:planner"]["status"], "active")
                self.assertFalse((self.workspace / "calc.py").exists())
            finally:
                release.set()
            deadline = time.monotonic() + 10
            while True:
                state = service.get_session(sid)
                if state["run"]["finished_at"] or time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
            self.assertEqual(state["run"]["status"], "verified", state["run"])
            self.assertEqual((self.workspace / "calc.py").read_bytes(), source)
            self.assertFalse(replies)
            events = next(service.event_batches(sid, 0, ephemeral_after=0, stop=lambda: False))
            payloads = [event["payload"] for event in events if event["type"] == "agent.status"]
            for node_id, parent, depth, role in (
                ("swarm:planner", "orchestrator", 1, "specialist"),
                ("swarm:worker:calc.py", "swarm:planner", 2, "worker"),
                ("swarm:falsifier", "orchestrator", 1, "specialist"),
                ("swarm:integration", "orchestrator", 1, "gate"),
                ("swarm:verifier", "orchestrator", 1, "gate"),
            ):
                with self.subTest(node=node_id):
                    records = [row for row in payloads if row["agent_id"] == node_id]
                    self.assertEqual((records[0]["status"], records[-1]["status"]), ("active", "completed"))
                    self.assertTrue(all((row["id"], row["parent_id"], row["depth"], row["role"]) == (node_id, parent, depth, role)
                                        for row in records))
            worker_records = [row for row in payloads if row["agent_id"] == "swarm:worker:calc.py"]
            self.assertTrue(all(row["target_files"] == ["calc.py"] for row in worker_records))
            self.assertTrue(any(event == "layer_catch" and data["layer"] == "layer1_syntax" for event, data in caught_events))
            self.assertTrue(any(row.get("summary") and row["status"] == "active" for row in worker_records[1:]))

    def test_runtime_modules_import_without_facade_dependencies_or_cycles(self):
        package = "hivo.desktop"
        names = {f"{package}.{name}" for name in (
            "runtime_common", "workspace_files", "db_schema", "git_ops", "model_discovery",
        )}
        graph = {}
        for name in sorted(names):
            module = import_module(name)
            dependencies = set()
            for node in ast.walk(ast.parse(Path(module.__file__).read_bytes())):
                if isinstance(node, ast.Import):
                    dependencies.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    origin = resolve_name("." * node.level + (node.module or ""), package) if node.level else node.module
                    dependencies.add(origin)
                    if origin == package:
                        dependencies.update(f"{package}.{alias.name}" for alias in node.names)
            self.assertNotIn(f"{package}.runtime_service", dependencies, name)
            self.assertNotIn(f"{package}.MiniHivoDesktopService", dependencies, name)
            graph[name] = dependencies & names

        while graph:
            leaves = {name for name, dependencies in graph.items() if not dependencies & graph.keys()}
            self.assertTrue(leaves, f"Desktop runtime import cycle: {graph}")
            for name in leaves:
                del graph[name]

    def test_inspection_patch_targets_cover_git_routes_and_python_terminal(self):
        (self.workspace / ".git").mkdir()
        replies = {
            "rev-parse": (0, b"true\n"),
            "config": (1, b""),
            "branch": (0, b"fixture-branch\n"),
            "status": (0, b" M visible.txt\0?? .env\0"),
            "diff": (0, b"diff --git a/visible.txt b/visible.txt\n+fixture patch\n"
                        b"diff --git a/.env b/.env\n+private fixture\n"),
        }
        actions = []

        def run(argv, cwd, env, deadline, limit):
            self.assertEqual(cwd, self.workspace)
            if argv[0] == sys.executable:
                self.assertEqual(argv[1:], ["-I", "-S", "-V"])
                actions.append("python")
                return subprocess.CompletedProcess(argv, 0, b"Python fixture\n", b"")
            self.assertEqual(argv[0], "fixture-git")
            action = next(arg for arg in argv[1:] if arg in replies)
            actions.append(action)
            code, stdout = replies[action]
            return subprocess.CompletedProcess(argv, code, stdout, b"")

        with (
            self._studio() as (service, wid),
            patch("hivo.desktop.runtime_service._inspection_executable", return_value="fixture-git") as executable,
            patch("hivo.desktop.runtime_service._capture_inspection", side_effect=run),
        ):
            status = service.get_git_status(wid)
            self.assertEqual((status["branch"], status["changed_files"]), ("fixture-branch", ["visible.txt"]))
            self.assertNotIn(".env", status["status_text"])
            for result in (service.get_git_diff(wid)["diff"],
                           service.run_workspace_command(wid, {"command": "git diff"})["stdout"]):
                self.assertIn("+fixture patch", result)
                self.assertNotIn("private fixture", result)
            self.assertEqual(service.run_workspace_command(wid, {"command": "python -V"})["stdout"], "Python fixture\n")
            self.assertEqual(service.run_workspace_command(wid, {"command": "git diff -- ../outside"})["status"], "blocked")
            self.assertEqual(executable.call_args_list, [call("git", self.workspace, ANY)] * 3)
            self.assertEqual(actions, ["rev-parse", "config", "branch", "status",
                                       "rev-parse", "config", "diff", "rev-parse", "config", "diff", "python"])

    def test_isolated_terminal_timeout_uses_patched_capture_for_cleanup(self):
        (self.workspace / "test_checks.py").write_bytes(b"# controlled fixture\n")
        before = self._workspace_bytes()
        with (
            self._studio(safety_settings={"allowTestRuns": True}) as (service, wid),
            patch("hivo.desktop.runtime_service._inspection_executable", return_value="fixture-docker") as executable,
            patch("hivo.desktop.runtime_service._capture_inspection", side_effect=[
                subprocess.TimeoutExpired("fixture-docker", 15, output=b"partial output"),
                subprocess.CompletedProcess([], 0, b"", b""),
            ]) as capture,
        ):
            result = service.run_workspace_command(wid, {"command": "python -m unittest test_checks.py"})
            self.assertEqual((result["status"], result["exit_code"], result["stdout"]), ("failed", None, "partial output"))
            self.assertIn("inspection deadline", result["message"])
            executable.assert_called_once_with("docker", self.workspace, ANY)
            self.assertEqual(capture.call_count, 2)
            run, cleanup = (invocation.args[0] for invocation in capture.call_args_list)
            self.assertEqual(run[:2], ["fixture-docker", "run"])
            self.assertEqual(cleanup, ["fixture-docker", "rm", "--force", run[run.index("--name") + 1]])
            self.assertEqual(list(service.scratch_dir.glob("terminal_*")), [])
        self.assertEqual(self._workspace_bytes(), before)

    def test_provider_probe_patch_covers_discovery_and_health(self):
        local = "http://127.0.0.1:1"
        cloud = "http://127.0.0.1:2/v1"
        secret = "fixture-provider-secret"
        with (
            self._studio() as (service, _),
            patch.object(service, "_probe", side_effect=[
                {"models": [{"name": "fixture-coder:latest"}, {"name": "nomic-embed-text:latest"}]},
                {"data": {}},
                {},
                {"models": [{"name": "fixture-coder:latest"}]},
            ]) as probe,
            patch("hivo.desktop.docker_sandbox.probe_docker_status", return_value=SimpleNamespace(available=False)),
            patch("hivo.desktop.web_verifier._headless_chromium", side_effect=RuntimeError("fixture unavailable")),
        ):
            service.set_provider_settings({
                "cloud_planner": {"base_url": cloud, "api_key": secret},
                "ollama": {"base_url": local, "model": "fixture-coder"},
            })
            with self.assertRaises(ServiceError) as error:
                service.discover_models({"base_url": "http://example.invalid"})
            self.assertEqual(error.exception.status, 400)
            probe.assert_not_called()
            local_models = service.discover_models({})
            self.assertTrue(local_models["valid"])
            self.assertEqual([model["id"] for model in local_models["models"]], ["fixture-coder:latest"])
            cloud_models = service.discover_models({"provider_type": "openai_compatible"})
            self.assertFalse(cloud_models["valid"])
            self.assertEqual(cloud_models["models"], [])
            self.assertIn("invalid model list", cloud_models["error"])
            health = service.doctor()
            self.assertEqual((health["cloud_planner"]["status"], health["ollama"]["status"]), ("ok", "ok"))
            headers = {"Authorization": f"Bearer {secret}"}
            self.assertEqual(probe.call_args_list, [call(local + "/api/tags", None, timeout=4),
                                                   call(cloud + "/models", headers, timeout=6),
                                                   call(cloud + "/models", headers), call(local + "/api/tags")])

    def test_client_disconnects_close_silently_without_a_server_error_reply(self):
        errors = io.StringIO()
        with self._studio() as (service, wid), redirect_stderr(errors):
            sid = service.create_session(wid)["session_id"]
            for exc in (ConnectionAbortedError(10053, "aborted"), ConnectionResetError(10054, "reset"), BrokenPipeError()):
                with self.subTest(exc=type(exc).__name__), patch.object(_Handler, "_dispatch", side_effect=exc):
                    with self.assertRaises(ConnectionError):  # closed without a 500 reply
                        self._request("GET", f"/api/sessions/{sid}")

            original, raised = _Handler.end_headers, []

            def abort_event_headers(handler):
                if handler.path.endswith("/events") and not raised:
                    raised.append(True)
                    raise ConnectionAbortedError(10053, "aborted")
                return original(handler)

            with patch.object(_Handler, "end_headers", abort_event_headers):
                with self.assertRaises(ConnectionError):
                    self._request("GET", f"/api/sessions/{sid}/events")
            self.assertEqual(raised, [True])

            try:
                raise ConnectionResetError(10054, "reset")
            except ConnectionError:
                self.server.handle_error(None, ("127.0.0.1", 1))
            try:
                raise TimeoutError("slow client")
            except TimeoutError:
                self.server.handle_error(None, ("127.0.0.1", 1))
            self.assertEqual(errors.getvalue(), "")
            try:
                raise RuntimeError("genuine server bug")
            except RuntimeError:
                self.server.handle_error(None, ("127.0.0.1", 1))
            self.assertIn("RuntimeError: genuine server bug", errors.getvalue())

    def test_provider_settings_save_localhost_as_literal_loopback_and_reject_remote_hosts(self):
        with self._studio() as (service, _):
            for given in ("http://localhost:11434", "http://localhost:11434/", "HTTP://LOCALHOST:11434/"):
                with self.subTest(given=given):
                    saved = service.set_provider_settings({"ollama": {"base_url": given, "model": "fixture-coder"}})
                    self.assertEqual(saved["ollama"]["base_url"], "http://127.0.0.1:11434")
            before = service.get_provider_settings()
            for bad in ("http://example.com:11434", "http://localhost", "http://localhost:11434/api",
                        "http://localhost.evil.test:11434", "https://localhost:11434", "http://user@localhost:11434"):
                with self.subTest(bad=bad), self.assertRaises((ServiceError, ValueError)):
                    service.set_provider_settings({"ollama": {"base_url": bad, "model": "fixture-coder"}})
            self.assertEqual(service.get_provider_settings(), before)

    def test_cancelled_run_refuses_to_resume_or_accept_its_pending_answer(self):
        class AskPlanner:
            def chat_stream(self, messages, *, on_text_delta=None, **kwargs):
                yield "Need a decision. "
                return ModelResponse(tool_calls=({"id": uuid4().hex, "type": "function", "function": {
                    "name": "ask_user", "arguments": {"question": "Which greeting?", "options": ["Hello", "Bye"]}}},),
                    finish_reason="tool_calls")

        def wait_for(service, sid, *statuses):
            until = time.monotonic() + 20
            while time.monotonic() < until:
                run = service.get_session(sid)["run"]
                if run and run["status"] in statuses:
                    return run["status"]
                time.sleep(0.025)
            self.fail(f"run never reached {statuses}")

        with self._studio(orchestrator_client_factory=lambda: AskPlanner()) as (service, wid):
            sid = service.create_session(wid)["session_id"]
            service.submit_turn(sid, {"message": "Create hello.html that displays Hello World.", "client_message_id": "c1"})
            wait_for(service, sid, "waiting_clarification")
            service.control(sid, "cancel")
            for attempt in range(2):
                with self.assertRaises(ServiceError) as refused:
                    service.resolve_clarification(sid, {"answers": "Hello"})
                self.assertEqual(refused.exception.status, 409)
                if attempt == 0:
                    self.assertEqual(wait_for(service, sid, "cancelled"), "cancelled")
            with self.assertRaises(ServiceError) as resumed:
                service.control(sid, "resume")
            self.assertEqual(resumed.exception.status, 409)
            self.assertFalse((self.workspace / "hello.html").exists())


class DesktopEdgeCaseUnitTests(unittest.TestCase):
    def setUp(self):
        self.base = Path.cwd().resolve() / f".desktop-edgecase-{uuid4().hex}"
        self.workspace = self.base / "workspace"
        self.workspace.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)

    @staticmethod
    def _visible(chunks):
        emitted = []
        text = _VisibleText(emitted.append)
        for chunk in chunks:
            text.feed(chunk)
        text.flush()
        return emitted

    def test_visible_text_masks_credentials_split_across_chunks(self):
        secret = "sk-abcdef1234567890XYZ"
        for cut in range(len("sk-") + 1, len(secret)):
            with self.subTest(cut=cut):
                emitted = self._visible(["key ", secret[:cut], secret[cut:], " end"])
                self.assertNotIn("abcdef", "".join(emitted))
                self.assertEqual("".join(emitted), "key [REDACTED] end")
        bearer = self._visible(["Authorization: Bear", "er tok-123456 \nnext"])
        self.assertNotIn("tok-123456", "".join(bearer))
        self.assertEqual(self._visible(["a task-", "list ok"]), ["a task-", "list ok"])  # "task-" is ordinary text, not a key

    def test_visible_text_hides_think_tags_split_anywhere_and_keeps_literal_angle_brackets(self):
        text = "Hello <think >secret reasoning</think >world"
        for cut in range(1, len(text)):
            with self.subTest(cut=cut):
                joined = "".join(self._visible([text[:cut], text[cut:]]))
                self.assertEqual(joined, "Hello world")
        self.assertEqual("".join(self._visible(["a <", " b"])), "a < b")
        self.assertEqual("".join(self._visible(["x <think", "> never closed"])), "x ")

    def test_intake_folds_teh_marbuta_and_ignores_polite_or_scoping_prefixes(self):
        router = IntakeRouter(workspace_id="w", session_id="s", run_id="r")
        route = lambda prompt, policy="auto_safe": router.classify_and_compile_request(prompt, self.workspace, "auto", policy)
        for spelling in ("اضافة ملف notes.txt", "اضافه ملف notes.txt", "من فضلك اضف ملف notes.txt"):
            with self.subTest(spelling=spelling):
                decision = route(spelling)
                self.assertEqual((decision.blocked_reason, decision.allowed_mutation_files), (None, ("notes.txt",)))
        self.assertEqual(route("اعمل قائمة مهام").blocked_reason, None)

        (self.workspace / "app.js").write_text("old", encoding="utf-8")
        (self.workspace / "style.css").write_text("old", encoding="utf-8")
        attached = route("عدل وapp.js وstyle.css")
        self.assertCountEqual(attached.allowed_mutation_files, ("app.js", "style.css"))
        self.assertNotIn("وapp.js", attached.allowed_mutation_files)

        # An edit phrased with "make" must stay an update, not a replacing creation.
        self.assertIsNone(route("اعمل تعديلات علي app.js").approval_request)
        self.assertEqual(route("اعمل app.js").approval_target_type, "overwrite")

    def test_intake_recognises_the_action_after_a_leading_file_scope(self):
        router = IntakeRouter(workspace_id="w", session_id="s", run_id="r")
        (self.workspace / "app.py").write_text("old", encoding="utf-8")
        for prompt in ("In app.py, add a greeting function", "in `app.py`: please fix the bug", "في app.py اضف دالة جديدة"):
            with self.subTest(prompt=prompt):
                decision = router.classify_and_compile_request(prompt, self.workspace)
                self.assertEqual((decision.effective_mode, decision.blocked_reason), ("plan_first", None))
                self.assertEqual(decision.allowed_mutation_files, ("app.py",))
        for question in ("In app.py, what does main do?", "in app.py explain the loop"):
            with self.subTest(question=question):
                decision = router.classify_and_compile_request(question, self.workspace)
                self.assertEqual((decision.effective_mode, decision.allowed_mutation_files), ("chat", ()))
        deleting = router.classify_and_compile_request("In app.py, delete the file", self.workspace, "auto", "autopilot")
        self.assertEqual(deleting.approval_target_type, "delete")
        self.assertEqual((self.workspace / "app.py").read_text(encoding="utf-8"), "old")

        typed = router.classify_and_compile_request(
            "Create calc.py defining def add(a: int, b: int) -> int: return a + b", self.workspace, "swarm",
        )
        self.assertEqual((typed.blocked_reason, typed.allowed_mutation_files), (None, ("calc.py",)))
        drive = router.classify_and_compile_request("Create C:escape.py", self.workspace, "single_file", "autopilot")
        self.assertEqual(drive.blocked_reason, "PATH_OUTSIDE_WORKSPACE")

    def test_web_verifier_closes_browser_before_server_and_ignores_teardown_errors(self):
        events = []

        @contextmanager
        def tracked(name, value):
            events.append(f"{name}:open")
            try:
                yield value
            finally:
                events.append(f"{name}:close")

        (self.workspace / "index.html").write_text("<!doctype html><h1>Hi</h1>", encoding="utf-8")
        verifier = WebBehavioralVerifier(self.workspace, timeout_ms=500)
        with (
            patch("hivo.desktop.web_verifier._serve_workspace", lambda root: tracked("server", "http://127.0.0.1:1")),
            patch("hivo.desktop.web_verifier._headless_chromium", lambda timeout: tracked("browser", object())),
            patch.object(WebBehavioralVerifier, "_run", lambda *args: events.append("run")),
        ):
            self.assertEqual(verifier.verify().status, "verified_passed")
        self.assertEqual(events, ["server:open", "browser:open", "run", "browser:close", "server:close"])

        browser = SimpleNamespace(close=lambda: (_ for _ in ()).throw(RuntimeError("driver already gone")))
        playwright = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **kwargs: browser))
        manager = MagicMock()
        manager.__enter__.return_value = playwright
        with patch.dict(sys.modules, {"playwright.sync_api": SimpleNamespace(sync_playwright=lambda: manager)}):
            with self.assertRaises(web_verifier._Failed):  # the verification outcome survives the broken close
                with web_verifier._headless_chromium(500):
                    raise web_verifier._Failed("page assertion failed")
            with web_verifier._headless_chromium(500) as launched:
                self.assertIs(launched, browser)

        created = []

        class RecordingServer(web_verifier.ThreadingHTTPServer):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.daemon_threads = False
                created.append(self)

        with patch.object(web_verifier, "ThreadingHTTPServer", RecordingServer):
            with web_verifier._serve_workspace(self.workspace):
                self.assertTrue(created[0].daemon_threads)

    def test_python_verifier_cleanup_survives_read_only_files_and_locked_scratch(self):
        (self.workspace / "tool.py").write_text("print('ok')\n", encoding="utf-8")
        locked = self.workspace / "locked.txt"
        locked.write_text("fixture", encoding="utf-8")
        locked.chmod(stat.S_IREAD)
        self.addCleanup(locked.chmod, stat.S_IREAD | stat.S_IWRITE)
        spec = PythonBehaviorSpec(target_files=("tool.py",), entrypoint="tool.py",
                                  valid_cases=(CliCase(label="runs", args=(), stdout_contains=("ok",)),))
        scratch, real_mkdtemp = [], tempfile.mkdtemp

        def recording_mkdtemp(*args, **kwargs):
            scratch.append(Path(real_mkdtemp(*args, **kwargs)))
            return str(scratch[-1])

        with patch("hivo.desktop.python_verifier.tempfile.mkdtemp", recording_mkdtemp):
            checks = PythonBehavioralVerifier().verify_python_project(self.workspace, spec)
        self.assertEqual({check.check_id: check.status for check in checks}["python_cli_valid"], "verified_passed")
        self.assertFalse(scratch[0].exists())

        with patch("hivo.desktop.python_verifier.shutil.rmtree", side_effect=PermissionError(13, "in use")):
            checks = PythonBehavioralVerifier().verify_python_project(self.workspace, spec)
        self.assertEqual({check.check_id: check.status for check in checks}["python_cli_valid"], "verified_passed")
        shutil.rmtree(scratch[-1] if len(scratch) > 1 else scratch[0], ignore_errors=True)

    def test_process_supervisor_cleanup_never_masks_startup_failure(self):
        app_data = self.base / "appdata"
        service = ManagedServiceProcess(app_data_dir=app_data, cwd=self.base)
        directory = app_data / ".studio-session-fixture"
        directory.mkdir(parents=True)
        readonly = directory / "handshake.json"
        readonly.write_text("{}", encoding="utf-8")
        readonly.chmod(stat.S_IREAD)
        service._handshake_dir = directory
        service.stop()
        self.assertFalse(directory.exists())
        self.assertIsNone(service._handshake_dir)

        service = ManagedServiceProcess(app_data_dir=app_data, cwd=self.base)
        with (
            patch("hivo.desktop.process_supervisor.spawn_managed_process", side_effect=RuntimeError("spawn failed")),
            patch("hivo.desktop.process_supervisor.shutil.rmtree", side_effect=PermissionError(13, "in use")),
        ):
            with self.assertRaisesRegex(RuntimeError, "spawn failed"):
                service.start()
        self.assertIsNone(service.handshake)
        self.assertIsNone(service._handshake_dir)
        for leftover in app_data.glob(".studio-session-*"):
            shutil.rmtree(leftover, ignore_errors=True)
