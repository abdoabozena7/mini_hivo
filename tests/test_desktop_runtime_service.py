"""Controlled functional tests: real loopback transport, v2 tools and workspace bytes."""

from __future__ import annotations

from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import quote
from uuid import uuid4

from hivo.desktop.http_server import create_server, write_handshake
from hivo.desktop.protocol import HandshakeInfo, ServerEventEnvelope, sha256_hex
from hivo.desktop.runtime_service import MiniHivoDesktopService, ServiceError
from hivo.providers import ModelResponse

_HTML = b"<!doctype html>\n<html lang='en'><body><h1>Hello, World!</h1></body></html>\n"
_BAD_HTML = b"<!doctype html><html><head><title>Hello, World!</title></head><body><h1>Wrong</h1></body></html>"
_PROMPT = "Create hello.html that displays Hello World."
_TERMINAL = {"verified", "already_verified", "failed", "failed_provider", "completed", "cancelled"}


def _call(tool: str, **args: object) -> ModelResponse:
    return ModelResponse(tool_calls=({"id": uuid4().hex, "type": "function", "function": {"name": tool, "arguments": args}},),
                         finish_reason="tool_calls")


class _Planner:
    def __init__(self, *, block: threading.Event | None = None, clarify: bool = False, final: str = "Done.") -> None:
        self.block, self.clarify, self.final = block, clarify, final
        self.turns = 0

    def chat_stream(self, messages, *, on_text_delta=None, **kwargs):
        self.turns += 1
        if self.turns == 1:
            yield "First visible token. "
            if self.block is not None and not self.block.wait(12):
                raise AssertionError("Test did not release the second token")
            yield "Second visible token. "
            yield "<thi"
            yield "nk>private reasoning</think>"
            if self.clarify:
                return _call("ask_user", question="Which greeting should be visible?", options=["Hello World", "Goodbye"])
        if self.turns == 1 or (self.clarify and self.turns == 2):
            return _call("dispatch_worker", target_files=["hello.html"], task="Write the approved Hello World page.")
        return ModelResponse(content=self.final, finish_reason="stop")


class _Worker:
    def __init__(self, html: bytes = _HTML, *, overwrite: bool = False) -> None:
        self.html, self.overwrite = html, overwrite
        self.turns = 0

    def chat(self, messages, *, tools=None):
        self.turns += 1
        if self.turns == 1:
            return _call("write_file", path="hello.html", content=self.html.decode(), overwrite=self.overwrite)
        return ModelResponse(content="File written.", finish_reason="stop")


def _crash_child(appdata: str, workspace: str) -> None:
    from hivo.tools import fs_write

    original_write = fs_write.atomic_write_bytes

    def crash_after_write(target, data):
        original_write(target, data)
        if target == Path(workspace) / "hello.html":
            os._exit(57)

    fs_write.atomic_write_bytes = crash_after_write
    with MiniHivoDesktopService(appdata, orchestrator_client_factory=lambda: _Planner(), worker_client_factory=lambda: _Worker()) as svc:
        wid = svc.open_workspace(workspace)["workspace_id"]
        sid = svc.create_session(wid)["session_id"]
        svc.submit_turn(sid, {"message": _PROMPT, "client_message_id": "crash"})
        threading.Event().wait(15)


class DesktopRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path.cwd() / f".desktop-integration-{uuid4().hex}"
        self.base.mkdir()
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        self.appdata = self.base / "appdata"
        self.dirty = b"Uncommitted content\r\n\xff\x00\r\n"
        (self.workspace / "notes.txt").write_bytes(self.dirty)
        self.env = patch.dict(os.environ, {"OPENAI_API_KEY": "", "HIVO_CLOUD_API_KEY": "", "HIVO_CLOUD_PRESET": "openai",
                                          "OPENAI_BASE_URL": "", "HIVO_CLOUD_BASE_URL": "", "OLLAMA_BASE_URL": ""})
        self.env.start()
        self.addCleanup(self.env.stop)

    @contextmanager
    def running(self, **kwargs):
        with MiniHivoDesktopService(self.appdata, **kwargs) as service, create_server(service) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            self.server = server
            try:
                yield service, server
            finally:
                server.shutdown()
                thread.join(3)

    def request(self, method, path, body=None, *, auth=True, headers=None, raw=False):
        hdrs = {"X-Hivo-Auth-Token": self.server.auth_token} if auth else {}
        hdrs.update(headers or {})
        payload = None if body is None else json.dumps(body).encode("utf-8")
        if body is not None:
            hdrs["Content-Type"] = "application/json"
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=20)
        try:
            conn.request(method, path, payload, headers=hdrs)
            with conn.getresponse() as res:
                data = res.read()
                return res.status, (data if raw or not data else json.loads(data)), dict(res.getheaders())
        finally:
            conn.close()

    @contextmanager
    def events(self, sid, cursor=None, *, ticket=None):
        headers = {} if ticket else {"X-Hivo-Auth-Token": self.server.auth_token}
        if cursor is not None:
            headers["Last-Event-ID"] = str(cursor)
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=20)
        try:
            conn.request("GET", f"/api/sessions/{sid}/events" + (f"?stream_token={ticket}" if ticket else ""), headers=headers)
            with conn.getresponse() as res:
                self.assertEqual(res.status, 200)
                self.assertIn("text/event-stream", res.headers["Content-Type"])
                yield res
        finally:
            conn.close()

    def next_event(self, response):
        fields = {}
        while line := response.readline():
            text = line.decode("utf-8").rstrip("\r\n")
            if not text:
                if "data" not in fields:
                    continue
                event = json.loads(fields["data"])
                self.assertEqual(ServerEventEnvelope.from_dict(event).to_dict(), event)
                self.assertEqual(fields["id"], str(event["seq"]))
                self.assertEqual(fields["event"], event["type"])
                return event
            if not text.startswith(":"):
                key, value = text.split(":", 1)
                fields[key] = value.lstrip()
        self.fail("SSE stream closed before the requested frame")

    def until_event(self, response, predicate):
        seen = []
        until = time.monotonic() + 25
        while time.monotonic() < until:
            event = self.next_event(response)
            seen.append(event)
            if predicate(event):
                return seen
        self.fail(f"SSE did not deliver the expected frame: {[e['type'] for e in seen]}")

    def new_session(self, root=None):
        status, workspace, _ = self.request("POST", "/api/workspaces", {"path": str(root or self.workspace)})
        self.assertEqual(status, 200, workspace)
        wid = workspace["workspace_id"]
        status, session, _ = self.request("POST", f"/api/workspaces/{wid}/sessions", {"title": "Integration"})
        self.assertEqual(status, 201, session)
        return wid, session["session_id"]

    def turn(self, sid, token="first", **options):
        return self.request("POST", f"/api/sessions/{sid}/turns", {"client_message_id": token, "message": _PROMPT, **options})

    def snapshot(self, sid):
        status, snapshot, _ = self.request("GET", f"/api/sessions/{sid}")
        self.assertEqual(status, 200, snapshot)
        return snapshot

    def wait_state(self, sid, *statuses):
        until = time.monotonic() + 25
        while time.monotonic() < until:
            snapshot = self.snapshot(sid)
            if snapshot["run"] and snapshot["run"]["status"] in statuses:
                return snapshot
            time.sleep(0.025)
        self.fail(f"Pending run did not reach {statuses}: {snapshot['run']}")

    def test_loopback_stream_write_verify_replay_and_reopen(self):
        release = threading.Event()
        self.addCleanup(release.set)
        planner, worker = _Planner(block=release), _Worker()
        with self.running(orchestrator_client_factory=lambda cfg: planner, worker_client_factory=lambda: worker) as (service, server):
            path = self.appdata / "handshake.json"
            write_handshake(path, server.handshake_info)
            self.assertEqual(HandshakeInfo.from_dict(json.loads(path.read_bytes())).port, server.server_port)
            self.assertEqual(self.request("GET", "/api/health", auth=False)[0], 401)
            self.assertEqual(self.request("GET", "/api/health", headers={"Origin": "http://localhost.evil.invalid"})[0], 403)
            status, health, headers = self.request("GET", "/api/health", auth=False,
                headers={"Authorization": f"Bearer {server.auth_token}", "Origin": "http://localhost:5173"})
            self.assertEqual((status, health["status"], headers["Access-Control-Allow-Origin"]), (200, "ok", "http://localhost:5173"))
            wid, sid = self.new_session()
            _, other_sid = self.new_session()
            _, grant, _ = self.request("POST", f"/api/sessions/{sid}/stream-token")
            self.assertEqual(self.request("GET", f"/api/sessions/{other_sid}/events?stream_token={grant['stream_token']}", auth=False)[0], 401)
            self.assertEqual(self.request("GET", f"/api/health?token={grant['stream_token']}", auth=False)[0], 401)
            with self.events(sid, ticket=grant["stream_token"]) as socket:
                try:
                    status, submitted, _ = self.turn(sid)
                    self.assertEqual(status, 202, submitted)
                    self.assertFalse(submitted["deduplicated"])
                    status, duplicate, _ = self.turn(sid)
                    self.assertEqual((status, duplicate["deduplicated"], duplicate["run_id"]), (202, True, submitted["run_id"]))
                    self.assertEqual(self.turn(other_sid)[0], 409)
                    head = self.until_event(socket, lambda e: e["type"] == "message.delta")
                    first = head[-1]
                    self.assertTrue(first["ephemeral"])
                    self.assertEqual(first["payload"]["delta"], "First visible token. ")
                    self.assertFalse(release.is_set())
                    self.assertFalse((self.workspace / "hello.html").exists())
                finally:
                    release.set()
                tail = self.until_event(socket, lambda e: e["type"] == "run.status" and e["payload"]["status"] in _TERMINAL)
            events = head + tail
            self.assertEqual(tail[-1]["payload"]["status"], "verified", self.snapshot(sid))
            self.assertEqual((self.workspace / "hello.html").read_bytes(), _HTML)
            self.assertEqual((self.workspace / "notes.txt").read_bytes(), self.dirty)
            self.assertEqual({p.name for p in self.workspace.iterdir()}, {"hello.html", "notes.txt"})
            self.assertIn("Second visible token.", json.dumps(tail))
            self.assertNotIn("private reasoning", json.dumps(events))
            self.assertEqual([e["payload"]["state"] for e in events if e["type"] == "file.diff.updated"], ["proposed", "written", "verified"])
            self.assertTrue({"step.rationale", "plan.updated", "tool.started", "tool.completed", "checkpoint.created",
                             "verification.updated", "memory.updated", "message.completed"}.issubset({e["type"] for e in events}))
            self.assertIn("waiting", [e["payload"]["status"] for e in events if e["type"] == "agent.status"])
            with self.events(sid, cursor=first["seq"]) as socket:
                replay = self.until_event(socket, lambda e: e["seq"] == tail[-1]["seq"])
            self.assertEqual(replay, [e for e in tail if not e["ephemeral"]])
            snapshot = self.snapshot(sid)
            self.assertEqual(snapshot["run"]["verification_status"], "verified_passed")
            self.assertEqual(snapshot["diffs"][0]["post_sha256"], sha256_hex(_HTML))
            self.assertEqual([m["role"] for m in snapshot["messages"]], ["user", "assistant"])
            content_status, display, headers = self.request("GET", f"/api/workspaces/{wid}/preview/hello.html", raw=True)
            self.assertEqual((content_status, display), (200, _HTML))
            self.assertIn("sandbox", headers["Content-Security-Policy"])
            self.assertEqual(self.request("GET", f"/api/workspaces/{wid}/file?path={quote('../appdata/state.sqlite3')}")[0], 403)
            with closing(sqlite3.connect(service.db_path)) as db:
                self.assertEqual(db.execute("SELECT path, before_bytes, after_sha, phase FROM studio_mutations").fetchall(),
                                 [("hello.html", None, sha256_hex(_HTML), "written")])
        with self.running() as (_, _server):
            status, opened, _ = self.request("POST", "/api/workspaces", {"path": str(self.workspace)})
            self.assertEqual((status, opened["workspace_id"]), (200, wid))
            self.assertEqual(self.snapshot(sid)["messages"], snapshot["messages"])
            status, duplicate, _ = self.turn(sid)
            self.assertEqual((status, duplicate["deduplicated"], duplicate["run_id"]), (202, True, submitted["run_id"]))
            with self.events(sid, cursor=first["seq"]) as socket:
                reopened = self.until_event(socket, lambda e: e["seq"] == tail[-1]["seq"])
            self.assertEqual(reopened, replay)
            status, result, _ = self.request("POST", f"/api/sessions/{sid}/rollback", {"checkpoint_id": snapshot["checkpoints"][0]["checkpoint_id"]})
            self.assertEqual((status, result["restored_files"]), (200, ["hello.html"]))
            self.assertFalse((self.workspace / "hello.html").exists())
            self.assertEqual((self.workspace / "notes.txt").read_bytes(), self.dirty)

    def test_model_done_is_not_verification_and_preexisting_success_requires_no_provider(self):
        planner, worker = _Planner(final="تم"), _Worker(_BAD_HTML)
        with self.running(orchestrator_client_factory=lambda: planner, worker_client_factory=lambda: worker):
            _, sid = self.new_session()
            self.assertEqual(self.turn(sid)[0], 202)
            snapshot = self.wait_state(sid, *_TERMINAL)
            self.assertEqual((snapshot["run"]["status"], snapshot["run"]["verification_status"]), ("failed", "verified_failed"))
            self.assertEqual((self.workspace / "hello.html").read_bytes(), _BAD_HTML)
            self.assertFalse(snapshot["diffs"][0]["verified"])
            self.assertNotEqual(snapshot["messages"][-1]["content"], "تم")
            (self.workspace / "hello.html").write_bytes(_HTML)
            self.assertEqual(self.snapshot(sid)["diffs"][0]["state"], "user_modified")
            status, _, _ = self.request("POST", f"/api/sessions/{sid}/rollback", {"checkpoint_id": snapshot["checkpoints"][0]["checkpoint_id"]})
            self.assertEqual(status, 409)
            attempts = planner.turns, worker.turns
            self.assertEqual(self.turn(sid, "already")[0], 202)
            current = self.wait_state(sid, *_TERMINAL)
            self.assertEqual((current["run"]["status"], current["run"]["file_changes"]), ("already_verified", 0))
            self.assertEqual((planner.turns, worker.turns), attempts)
            self.assertEqual((self.workspace / "hello.html").read_bytes(), _HTML)

    def test_local_only_without_a_cloud_key_uses_default_ollama_client(self):
        requests = []

        class FakeOllama(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, payload, self.headers.get("Authorization")))
                draft = f"```html\n{_HTML.decode()}```"
                def message(content, done):
                    return {"model": payload["model"], "message": {"role": "assistant", "content": content},
                            "done": done, **({"done_reason": "stop"} if done else {})}
                if payload["stream"]:
                    body = "\n".join(json.dumps(value) for value in (message(draft[:10], False), message(draft[10:], True))) + "\n"
                else:
                    body = json.dumps(message(draft, True))
                data = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson" if payload["stream"] else "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        with ThreadingHTTPServer(("127.0.0.1", 0), FakeOllama) as ollama:
            worker = threading.Thread(target=ollama.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            worker.start()
            try:
                with self.running():
                    wid, sid = self.new_session()
                    status, settings, _ = self.request("POST", "/api/settings/providers", {"mode": "local_only", "ollama": {
                        "base_url": f"http://127.0.0.1:{ollama.server_port}", "model": "scripted-local:test"}})
                    self.assertEqual(status, 200, settings)
                    self.assertFalse(settings["cloud_planner"]["configured"])
                    self.assertEqual(self.request("POST", "/api/settings/providers", {"ollama_base_url": "https://example.invalid:11434"})[0], 400)
                    self.assertEqual(self.turn(sid, message="create a hello world html file")[0], 202)
                    state = self.wait_state(sid, *_TERMINAL)
                    self.assertEqual(state["run"]["status"], "verified", state)
                    self.assertEqual((self.workspace / "hello.html").read_bytes(), _HTML)
                    self.assertEqual([(path, auth, payload["model"]) for path, payload, auth in requests],
                                     [("/api/chat", None, "scripted-local:test")])
                    self.assertEqual([row["path"] for row in self.request("GET", f"/api/workspaces/{wid}/files")[1]["files"]],
                                     ["hello.html", "notes.txt"])
                    multi = "Create first.html and second.html that display Hello World."
                    self.assertEqual(self.turn(sid, "multi", message=multi)[0], 202)
                    second = self.wait_state(sid, *_TERMINAL)
                    self.assertEqual((second["run"]["status"], second["run"]["modified_files"]), ("verified", ["first.html", "second.html"]))
                    for target in ("first.html", "second.html"):
                        self.assertEqual((self.workspace / target).read_bytes(), _HTML)
                    self.assertEqual(len(requests), 3)
            finally:
                ollama.shutdown()
                worker.join(3)

    def test_stale_plan_approval_and_overwrite_rejection_preserve_user_bytes(self):
        path = self.workspace / "hello.html"
        path.write_bytes(_BAD_HTML)
        worker = _Worker(overwrite=True)
        with self.running(orchestrator_client_factory=lambda: _Planner(), worker_client_factory=lambda: worker):
            _, sid = self.new_session()
            self.assertEqual(self.turn(sid, approval_policy="plan_approval")[0], 202)
            state = self.wait_state(sid, "waiting_approval")
            approval = state["approvals"][0]
            self.assertEqual(approval["target_type"], "plan")
            path.write_bytes(_BAD_HTML + b"\r\n<!-- user change -->")
            before = path.read_bytes()
            status, rejection, _ = self.request("POST", f"/api/sessions/{sid}/approvals/{approval['approval_id']}", {"decision": "approve"})
            self.assertEqual((status, rejection["code"]), (409, "stale_approval"))
            self.assertEqual(self.wait_state(sid, *_TERMINAL)["run"]["status"], "failed")
            self.assertEqual(worker.turns, 0)
            self.assertEqual(self.turn(sid, "overwrite")[0], 202)
            state = self.wait_state(sid, "waiting_approval")
            approval = state["approvals"][0]
            self.assertEqual(approval["target_type"], "overwrite")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(self.request("POST", f"/api/sessions/{sid}/approvals/{approval['approval_id']}", {"decision": "reject"})[0], 200)
            self.assertEqual(self.wait_state(sid, *_TERMINAL)["run"]["status"], "failed")
            self.assertEqual(path.read_bytes(), before)

    def test_clarification_pause_and_cancel_hold_mutations(self):
        planner = _Planner(clarify=True)
        with self.running(orchestrator_client_factory=lambda: planner, worker_client_factory=lambda: _Worker()):
            _, sid = self.new_session()
            self.assertEqual(self.turn(sid)[0], 202)
            self.wait_state(sid, "waiting_clarification")
            self.assertFalse((self.workspace / "hello.html").exists())
            self.assertEqual(self.request("POST", f"/api/sessions/{sid}/clarifications", {"answers": {}})[0], 400)
            self.assertEqual(self.request("POST", f"/api/sessions/{sid}/control", {"action": "pause"})[0], 200)
            self.assertEqual(self.request("POST", f"/api/sessions/{sid}/clarifications", {"answers": {"greeting": "Hello World"}})[0], 200)
            self.wait_state(sid, "paused")
            self.assertFalse((self.workspace / "hello.html").exists())
            self.assertEqual(self.request("POST", f"/api/sessions/{sid}/control", {"action": "cancel"})[0], 200)
            self.assertEqual(self.wait_state(sid, *_TERMINAL)["run"]["status"], "cancelled")
            self.assertFalse((self.workspace / "hello.html").exists())
            self.assertEqual(self.request("POST", f"/api/sessions/{sid}/control", {"action": "resume"})[0], 409)

    def test_project_memory_and_credentials_remain_scoped(self):
        other = self.base / "another-project"
        other.mkdir()
        marker = "ephemeral-fake-secret-1234"
        with self.running() as (service, _):
            self.assertEqual(self.request("POST", "/api/workspaces", {"path": str(self.appdata)})[0], 400)
            with self.assertRaises(ServiceError) as busy:
                MiniHivoDesktopService(self.appdata)
            self.assertEqual(busy.exception.status, 409)
            wid, sid = self.new_session()
            other_id, _ = self.new_session(other)
            status, settings, _ = self.request("POST", "/api/settings/providers", {"api_key": marker, "cloud_model": "test-model"})
            self.assertEqual(status, 200)
            self.assertTrue(settings["cloud_planner"]["configured"])
            self.assertNotIn(marker, json.dumps(settings))
            self.assertNotIn(marker, json.dumps(self.request("GET", "/api/settings/providers")[1]))
            self.assertEqual(self.request("PUT", "/api/provider-secrets/gemini", {"api_key": marker}, auth=False)[0], 401)
            status, configured, _ = self.request("PUT", "/api/provider-secrets/gemini", {"api_key": marker})
            self.assertEqual((status, configured), (200, {"configured": True}))
            self.assertEqual(self.request("DELETE", "/api/provider-secrets/gemini")[1], {"configured": False})
            self.assertEqual(self.request("POST", f"/api/workspaces/{wid}/memory", {"source_type": "verified_fact", "content": "fake"})[0], 400)
            status, decision, _ = self.request("POST", f"/api/workspaces/{wid}/memory", {"content": "Use semantic headings.", "source_path": "notes.txt"})
            self.assertEqual((status, decision["workspace_id"], decision["source_type"]), (201, wid, "user_decision"))
            self.assertEqual(self.request("GET", f"/api/workspaces/{other_id}/memory")[1]["memory"], [])
            self.assertEqual(self.request("DELETE", f"/api/workspaces/{other_id}/memory/{decision['memory_id']}")[0], 404)
            (self.workspace / "notes.txt").write_bytes(b"new content")
            self.assertTrue(self.request("GET", f"/api/workspaces/{wid}/memory")[1]["memory"][0]["stale"])
            self.assertEqual(self.request("DELETE", f"/api/workspaces/{wid}/memory")[1]["deleted"], 1)
            with closing(sqlite3.connect(service.db_path)) as db:
                self.assertNotIn(marker, db.execute("SELECT body FROM studio_settings").fetchone()[0])
            self.assertEqual(self.snapshot(sid)["messages"], [])
        with self.running():
            settings = self.request("GET", "/api/settings/providers")[1]
            self.assertEqual(settings["cloud_planner"]["model"], "test-model")
            self.assertFalse(settings["cloud_planner"]["configured"])

    def test_explicit_delete_waits_for_approval_and_remains_reversible(self):
        target = self.workspace / "hello.html"
        target.write_bytes(_HTML)

        class DeleteWorker:
            def chat(self, messages, *, tools=None):
                if any(msg["role"] == "tool" for msg in messages):
                    return ModelResponse(content="Removed.", finish_reason="stop")
                return _call("delete_file", path="hello.html")

        with self.running(worker_client_factory=DeleteWorker):
            _, sid = self.new_session()
            self.assertEqual(self.turn(sid, message="Delete hello.html")[0], 202)
            pending = self.wait_state(sid, "waiting_approval")
            approval = pending["approvals"][0]
            self.assertEqual(approval["target_type"], "delete")
            self.assertEqual(target.read_bytes(), _HTML)
            self.assertEqual(self.request("POST", f"/api/sessions/{sid}/approvals/{approval['approval_id']}", {"decision": "approve"})[0], 200)
            finished = self.wait_state(sid, *_TERMINAL)
            self.assertEqual(finished["run"]["status"], "verified")
            self.assertFalse(target.exists())
            self.assertEqual(finished["diffs"][0]["change_type"], "deleted")
            self.assertEqual(self.request("POST", f"/api/sessions/{sid}/rollback",
                             {"checkpoint_id": finished["checkpoints"][0]["checkpoint_id"]})[0], 200)
            self.assertEqual(target.read_bytes(), _HTML)
            self.assertEqual((self.workspace / "notes.txt").read_bytes(), self.dirty)

    def test_cli_writes_authenticated_ephemeral_port_handshake(self):
        handshake = self.base / "handshake.json"
        executable = getattr(sys, "_base_executable", sys.executable)
        cmd = [executable, "-m", "hivo.desktop.http_server", "--host", "127.0.0.1", "--port", "0",
               "--handshake-file", str(handshake), "--app-data-dir", str(self.appdata)]
        process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            until = time.monotonic() + 10
            while not handshake.exists() and process.poll() is None and time.monotonic() < until:
                time.sleep(0.02)
            if process.poll() is not None:
                self.fail(process.stderr.read().decode("utf-8", errors="replace"))
            info = HandshakeInfo.from_dict(json.loads(handshake.read_bytes()))
            self.assertEqual(info.pid, process.pid)
            with closing(HTTPConnection("127.0.0.1", info.port, timeout=5)) as conn:
                conn.request("GET", "/api/health", headers={"X-Hivo-Auth-Token": "wrong"})
                response = conn.getresponse()
                self.assertEqual(response.status, 401)
                response.read()
                conn.request("GET", "/api/health", headers={"X-Hivo-Auth-Token": info.auth_token})
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read())["pid"], info.pid)
        finally:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=10)

    def test_crash_after_disk_write_is_reconciled_without_replaying(self):
        command = "import sys; from tests.test_desktop_runtime_service import _crash_child; _crash_child(*sys.argv[1:])"
        child = subprocess.run([sys.executable, "-c", command, str(self.appdata), str(self.workspace)],
                               capture_output=True, timeout=20, check=False)
        self.assertEqual(child.returncode, 57, child.stderr.decode("utf-8", errors="replace"))
        self.assertEqual((self.workspace / "hello.html").read_bytes(), _HTML)
        with closing(sqlite3.connect(self.appdata / "state.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT phase FROM studio_mutations").fetchone()[0], "prepared")
        with self.running():
            status, desk, _ = self.request("POST", "/api/workspaces", {"path": str(self.workspace)})
            self.assertEqual(status, 200)
            sid = self.request("GET", f"/api/workspaces/{desk['workspace_id']}/sessions")[1]["sessions"][0]["session_id"]
            recovered = self.snapshot(sid)
            self.assertEqual((recovered["run"]["status"], recovered["run"]["verification_status"]), ("failed", "verification_unavailable"))
            self.assertEqual(recovered["diffs"][0]["state"], "written")
            self.assertEqual((self.workspace / "hello.html").read_bytes(), _HTML)
            self.assertEqual((self.workspace / "notes.txt").read_bytes(), self.dirty)


if __name__ == "__main__":
    unittest.main()
