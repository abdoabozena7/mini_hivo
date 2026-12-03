"""Offline installed-layout smoke: only the loopback model response is scripted.

When built, the Windows release supplies the staged service, and its executable,
installer, and manifest are checked. Neither the installer nor WebView is launched.
"""

from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
from threading import Thread
from time import monotonic, sleep
import unittest
from urllib.parse import urlencode

if os.name == "nt":
    import _winapi

from hivo.desktop.process_supervisor import (
    _windows_parent_pids,
    _windows_process_birth,
    poll_managed_process,
    spawn_managed_process,
    terminate_process_tree,
)

_ROOT = Path(__file__).resolve().parents[1]
_STUDIO_DIST = _ROOT / "apps" / "studio" / "dist"
_RELEASE = _ROOT / "output" / "windows-release"
_BUNDLE = _RELEASE / "MiniHivoDesktop"
_MANIFEST = "release-manifest.json"
_EXE = "mini-hivo-desktop.exe"
_INSTALLER = "Install-MiniHivoDesktop.ps1"
_NOTICES = "THIRD_PARTY_NOTICES.md"
_PROMPT = "create a hello world html file"
_HTML = b'<!doctype html>\n<html lang="en"><body><h1>Hello World</h1></body></html>\n'
_MODEL = "installed-smoke:latest"
_TERMINAL = {"verified", "already_verified", "failed", "failed_provider", "completed", "cancelled"}

_RUN_SERVICE = """
import importlib.util, os, runpy, sys
from pathlib import Path
root, workdir = map(Path, sys.argv[1:3])
del sys.argv[1:3]
assert os.environ['PYTHONPATH'] == str(root)
assert Path.cwd() == workdir and not any(workdir.iterdir())
module = 'hivo.desktop.http_server'
assert Path(importlib.util.find_spec(module).origin).resolve() == root / 'hivo' / 'desktop' / 'http_server.py'
runpy.run_module(module, run_name='__main__', alter_sys=True)
"""


def _sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


class _ObservedProcessTree:
    def __init__(self, proc, handles):
        self.pids = {proc.pid}
        self.handles = handles
        if os.name == "nt":
            self.windows_handles = {proc.pid: int(proc._handle)}

    def live(self):
        if os.name == "nt":
            return self._windows_live()
        lines = subprocess.check_output(["ps", "-axo", "pid=,ppid="], text=True, timeout=5)
        parents = dict(tuple(map(int, row.split())) for row in lines.splitlines() if row.strip())
        while children := {pid for pid, parent in parents.items() if parent in self.pids} - self.pids:
            self.pids.update(children)
        return self.pids.intersection(parents)

    def _windows_live(self):
        # Windows can reuse an exited parent's PID while its old descendants still refer to it.
        # Check birth times and pin the handles of the actual descendants across shutdown.
        parents = _windows_parent_pids()
        seen = set(self.windows_handles)
        while candidates := {pid for pid, parent in parents.items() if parent in self.windows_handles} - seen:
            seen.update(candidates)
            for pid in candidates:
                try:
                    handle = _winapi.OpenProcess(0x00101000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
                except OSError as exc:
                    if exc.winerror in {5, 87}:  # Protected process or one that exited during enumeration.
                        continue
                    raise
                with ExitStack() as candidate:
                    candidate.callback(_winapi.CloseHandle, handle)
                    parent_handle = self.windows_handles[parents[pid]]
                    if _windows_process_birth(handle) >= _windows_process_birth(parent_handle):
                        self.windows_handles[pid] = handle
                        self.handles.enter_context(candidate.pop_all())
        return {pid for pid, handle in self.windows_handles.items() if _winapi.WaitForSingleObject(handle, 0) != 0}


@contextmanager
def _scripted_ollama():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, content_type, payload):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            if self.path != "/api/tags":
                return self.send_error(404)
            self.reply("application/json", json.dumps({"models": [{"name": _MODEL}]}).encode())

        def do_POST(self):
            if self.path != "/api/chat":
                return self.send_error(404)
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(request)
            if request.get("model") != _MODEL:
                return self.send_error(400)
            draft = f"```html\n{_HTML.decode('utf-8')}```"
            message = {"role": "assistant", "content": draft}
            done = {"model": _MODEL, "done": True, "done_reason": "stop"}
            if request.get("stream"):
                chunks = [{"model": _MODEL, "message": message, "done": False}, done]
                self.reply("application/x-ndjson", "".join(json.dumps(row) + "\n" for row in chunks).encode())
            else:
                self.reply("application/json", json.dumps({**done, "message": message}).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            thread.join(5)


class InstalledReleaseSmokeTests(unittest.TestCase):
    def setUp(self):
        temp = Path(tempfile.gettempdir()).resolve()
        self.assertFalse(any((p / ".git").exists() for p in (temp, *temp.parents)),
                         "The smoke test needs a user temp directory outside any Git checkout")
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(dir=temp, prefix="mini-hivo-release-")))
        self.install = self.base / "MiniHivoInstalledApp"
        self.dist = self.install / "apps" / "studio" / "dist"
        self.app_data = self.base / "app-data"
        self.cwd = self.base / "empty-cwd"
        self.workspace = self.base / "user-folder"
        for path in (self.install, self.app_data, self.cwd, self.workspace):
            path.mkdir()

    def stage_service(self):
        bundle = _BUNDLE if (_BUNDLE / _MANIFEST).is_file() else None
        package = bundle / "resources" / "service" / "hivo" if bundle else _ROOT / "hivo"
        shutil.copytree(package, self.install / "hivo", ignore=shutil.ignore_patterns("__pycache__", "*.py[co]"))
        notice = (bundle or _ROOT) / _NOTICES
        shutil.copy2(notice, self.install / _NOTICES)
        self.assertEqual(_sha256(self.install / _NOTICES), _sha256(notice))
        if (_STUDIO_DIST / "index.html").is_file():
            shutil.copytree(_STUDIO_DIST, self.dist)

    @contextmanager
    def service(self):
        # Do not inherit editable installations, model keys, user configuration or Git metadata.
        env = {key: value for key, value in os.environ.items()
               if key.upper() in {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT"}}
        env.update(dict.fromkeys(("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR"),
                                 str(self.app_data)))
        env["PYTHONPATH"] = str(self.install)
        handshake = self.app_data / "handshake.json"
        self.assertFalse(handshake.exists(), "Expected each launch to publish a fresh handshake")
        proc, job = spawn_managed_process(
            [sys.executable, "-B", "-P", "-S", "-c", _RUN_SERVICE, str(self.install), str(self.cwd),
             "--port", "0", "--handshake-file", str(handshake), "--app-data-dir", str(self.app_data)],
            cwd=self.cwd, env=env, stdout=subprocess.DEVNULL,
        )
        with ExitStack() as handles:
            tree = _ObservedProcessTree(proc, handles)
            info = None
            try:
                deadline = monotonic() + 15
                while not handshake.is_file():
                    self.assertIsNone(poll_managed_process(proc, job), "Staged service exited before its handshake")
                    if monotonic() >= deadline:
                        self.fail("Timed out waiting for the staged service handshake")
                    sleep(0.025)
                info = json.loads(handshake.read_bytes())
                self.assertIn(info["pid"], tree.live(), "Handshake did not come from the launched process tree")
                health = self.api(info, "GET", "/api/health")
                self.assertEqual((health["status"], health["protocol_version"], health["pid"]),
                                 ("ok", "1.0.0", info["pid"]))
                yield info
            finally:
                try:
                    tree.live()
                finally:
                    terminate_process_tree(proc, job=job)
                    handshake.unlink(missing_ok=True)
                deadline = monotonic() + 5
                while leaked := tree.live():
                    if monotonic() >= deadline:
                        self.fail(f"Expected 0 leaked service processes; still running: {sorted(leaked)}")
                    sleep(0.05)
                if info is not None:
                    with self.assertRaises(OSError), socket.create_connection(("127.0.0.1", info["port"]), timeout=0.5):
                        pass
                self.assertEqual(list(self.cwd.iterdir()), [], "The service wrote into its empty working directory")

    def request(self, info, method, path, *, status=200, body=None, auth=True):
        headers = {"X-Hivo-Auth-Token": info["auth_token"]} if auth else {}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        with closing(HTTPConnection("127.0.0.1", info["port"], timeout=10)) as conn:
            conn.request(method, path, body=data, headers=headers)
            with conn.getresponse() as response:
                output = response.read()
                self.assertEqual(response.status, status, f"{method} {path}: {output[:512]!r}")
                return output, response.headers.get_content_type()

    def api(self, info, method, path, **kwargs):
        data, content_type = self.request(info, method, path, **kwargs)
        self.assertEqual(content_type, "application/json")
        return json.loads(data)

    @contextmanager
    def events(self, info, session, after=None):
        grant = self.api(info, "POST", f"{session}/stream-token")
        query = urlencode({"stream_token": grant["stream_token"]})
        headers = {"Accept": "text/event-stream"}
        if after is not None:
            headers["Last-Event-ID"] = str(after)
        with closing(HTTPConnection("127.0.0.1", info["port"], timeout=15)) as conn:
            conn.request("GET", f"{session}/events?{query}", headers=headers)
            with conn.getresponse() as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers.get_content_type(), "text/event-stream")
                yield response

    def through_terminal(self, response, run_id):
        deadline, fields, events = monotonic() + 30, {}, []
        for line in response:
            self.assertLess(monotonic(), deadline, "Timed out before the terminal SSE frame")
            line = line.decode("utf-8").rstrip("\r\n")
            if line.startswith(":"):
                continue
            if line:
                key, value = line.split(":", 1)
                fields[key] = value.lstrip()
            elif "data" in fields:
                event = json.loads(fields["data"])
                self.assertEqual((fields["id"], fields["event"]), (str(event["seq"]), event["type"]))
                events.append(event)
                fields.clear()
                if (event["run_id"] == run_id and event["type"] == "run.status"
                        and event["payload"]["status"] in _TERMINAL):
                    return events
        self.fail("The SSE stream closed before the run reached a terminal state")

    def test_staged_runtime_persists_gate0(self):
        self.stage_service()
        hello = self.workspace / "hello.html"
        turn = {"message": _PROMPT, "client_message_id": "installed-smoke-gate0"}
        self.assertEqual(list(self.workspace.iterdir()), [])
        with _scripted_ollama() as (endpoint, calls):
            with self.service() as info:
                self.request(info, "GET", "/api/health", status=401, auth=False)
                self.api(info, "POST", "/api/settings/providers", body={
                    "mode": "local_only", "ollama": {"base_url": endpoint, "model": _MODEL},
                })
                wid = self.api(info, "POST", "/api/workspaces", body={"path": str(self.workspace)})["workspace_id"]
                sessions = f"/api/workspaces/{wid}/sessions"
                sid = self.api(info, "POST", sessions, status=201, body={"title": "Installed smoke"})["session_id"]
                session = f"/api/sessions/{sid}"
                with self.events(info, session) as stream:
                    started = self.api(info, "POST", f"{session}/turns", status=202, body=turn)
                    self.assertFalse(started["deduplicated"])
                    run_id = started["run_id"]
                    events = self.through_terminal(stream, run_id)
                snapshot = self.api(info, "GET", session)
                self.assertEqual(events[-1]["payload"]["status"], "verified", snapshot["messages"])
                self.assertEqual(snapshot["run"]["status"], "verified")
                self.assertEqual(snapshot["run"]["verification_status"], "verified_passed")
                self.assertEqual(hello.read_bytes(), _HTML)
                self.assertEqual(set(self.workspace.rglob("*")), {hello}, "Unexpected SQLite, lock, or other user-folder artifact")
                self.assertTrue((self.app_data / "state.sqlite3").is_file())
                stat = hello.stat()
                file_identity = (stat.st_ino, stat.st_mtime_ns)
                self.assertEqual([(m["role"], m["content"]) for m in snapshot["messages"] if m["role"] == "user"],
                                 [("user", _PROMPT)])
                self.assertTrue(any(m["role"] == "assistant" and m["content"] for m in snapshot["messages"]))
                self.assertEqual(len(snapshot["diffs"]), 1)
                diff = snapshot["diffs"][0]
                self.assertEqual((diff["path"], diff["state"], diff["change_type"], diff["pre_sha256"], diff["post_sha256"]),
                                 ("hello.html", "verified", "added", None, _sha256(hello)))
                self.assertIn("+<html", diff["unified_diff"])
                self.assertTrue(any(c["status"] == "verified_passed" and "hello.html" in c["artifacts"]
                                    for c in snapshot["verification"]))
                self.assertLess(events[0]["seq"], events[-1]["seq"])
                self.assertTrue({"message.completed", "file.diff.updated", "verification.updated"}
                                .issubset({e["type"] for e in events if e["run_id"] == run_id}))
                self.assertTrue(any(_PROMPT in m["content"] for call in calls for m in call["messages"]
                                    if m["role"] == "user"), "No scripted model request for the user's task")
                model_calls = len(calls)
            with self.service() as reopened:
                self.assertNotEqual(info["auth_token"], reopened["auth_token"])
                self.assertIn(snapshot["session"], self.api(reopened, "GET", sessions)["sessions"])
                duplicate = self.api(reopened, "POST", f"{session}/turns", status=202, body=turn)
                self.assertEqual((duplicate["deduplicated"], duplicate["run_id"]), (True, run_id))
                self.assertEqual(self.api(reopened, "GET", session), snapshot)
                with self.events(reopened, session, after=events[0]["seq"]) as stream:
                    replay = self.through_terminal(stream, run_id)
                self.assertEqual(replay, [e for e in events[1:] if not e["ephemeral"]])
                self.assertEqual(len(calls), model_calls, "Restart/retry reran the model")
                self.assertEqual(hello.read_bytes(), _HTML)
                stat = hello.stat()
                self.assertEqual((stat.st_ino, stat.st_mtime_ns), file_identity, "Restart/retry rewrote hello.html")
                self.assertEqual(set(self.workspace.rglob("*")), {hello})

    def test_staged_studio_shell(self):
        if not (_STUDIO_DIST / "index.html").is_file():
            self.skipTest("Studio dist/index.html has not been built")
        self.stage_service()
        with self.service() as info:
            page, content_type = self.request(info, "GET", "/", auth=False)
            self.assertEqual(content_type, "text/html")
            self.assertEqual(page, (self.dist / "index.html").read_bytes())
            self.assertIn(b'<div id="root">', page, "Expected the compiled Studio shell")
            self.request(info, "GET", f"/{_NOTICES}", status=404, auth=False)

    def test_built_windows_release_digests(self):
        published = _RELEASE / _MANIFEST
        if not _BUNDLE.exists() and not published.exists():
            self.skipTest("No Windows release has been built in output/windows-release")
        for name in (_EXE, _INSTALLER, _MANIFEST):
            shutil.copy2(_BUNDLE / name, self.install / name)
        manifest = self.install / _MANIFEST
        # The builder publishes a separate copy; the manifest cannot hash itself.
        self.assertEqual(_sha256(manifest), _sha256(published), "Published and bundled manifest SHA-256 differ")
        document = json.loads(manifest.read_bytes())
        self.assertEqual((document["schema"], document["platform"]), (1, "windows-x64"))
        for field, name in (("entrypoint", _EXE), ("installer", _INSTALLER)):
            with self.subTest(artifact=name):
                self.assertEqual(document[field], name)
                rows = [row for row in document["artifacts"] if row["path"] == name]
                self.assertEqual(len(rows), 1, f"Expected one manifest digest for {name}")
                staged = self.install / name
                self.assertGreater(staged.stat().st_size, 0)
                self.assertEqual(staged.stat().st_size, rows[0]["size"], f"Size mismatch for {name}")
                self.assertEqual(_sha256(staged), rows[0]["sha256"], f"SHA-256 mismatch for {name}")
