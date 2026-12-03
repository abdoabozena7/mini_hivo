"""Offline Phase D checks against the real v2 streaming and persistence boundaries."""

from concurrent.futures import Future
from contextlib import closing, contextmanager
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading
from time import monotonic
import unittest
from unittest.mock import patch
from uuid import uuid4


_WAIT = 5.0
_FIRST = "أهلاً "
_SECOND = "بك"
_ARABIC = "مرحبا بالعالم"
_USER_EDIT = b"USER PRECIOUS EDIT"
_HTML = "<h1>Hello</h1>"
_SSE_DONE = b"data: [DONE]\n\n"
_SERVICE_ENV = {
    "HIVO_CLOUD_PRESET": "openai", "HIVO_CLOUD_BASE_URL": "https://example.invalid/v1",
    "HIVO_CLOUD_MODEL": "phase-d", "HIVO_CLOUD_API_KEY": "", "OPENAI_API_KEY": "",
    "OLLAMA_BASE_URL": "http://127.0.0.1:1", "HIVO_WORKER_MODEL": "phase-d",
}


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def _sse(delta=None, *, finish_reason=None):
    return b"data: " + _json_bytes({"model": "phase-d", "choices": [
        {"index": 0, "delta": delta or {}, "finish_reason": finish_reason},
    ]}) + b"\n\n"


def _ndjson(content="", *, done=False):
    return _json_bytes({
        "model": "phase-d",
        "message": {"role": "assistant", "content": content},
        "done": done,
        **({"done_reason": "stop"} if done else {}),
    }) + b"\n"


def _background(operation):
    outcome = Future()

    def run():
        try:
            outcome.set_result(operation())
        except BaseException as exc:
            outcome.set_exception(exc)

    threading.Thread(target=run, daemon=True).start()
    return outcome


def _fixture_directory(test):
    root = Path("tests", f".phase-d-{uuid4().hex}").resolve()
    root.mkdir()
    test.addCleanup(shutil.rmtree, root)
    return root


def _workspace_files(root):
    return {
        path.relative_to(root): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in root.rglob("*") if path.is_file()
    }


def _writes_in(workspace, writer):
    return [call.args[0] for call in writer.call_args_list if call.args[0].is_relative_to(workspace)]


def _tool_call(name, arguments, *, finish_reason=None):
    return _sse({"tool_calls": [{
        "index": 0,
        "id": f"call-{name}",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }]}, finish_reason=finish_reason)


def _successful_write_turn(request):
    body = json.loads(request)
    if any(message["role"] == "tool" for message in body["messages"]):
        yield _sse({"content": _FIRST})
        yield _sse({"content": _SECOND}, finish_reason="stop")
    else:
        args = json.dumps({"path": "hello.html", "content": _HTML})
        yield _tool_call("write_file", args, finish_reason="tool_calls")
    yield _SSE_DONE


def _rows(database, statement, params=()):
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as conn:
        return conn.execute(statement, params).fetchall()


def _client(provider, transport):
    from hivo.providers import EndpointConfig, create_client

    return create_client(
        EndpointConfig(provider, "http://127.0.0.1:1", "phase-d", max_retries=0),
        stream_transport=transport,
    )


class PhaseDStreamingReplayTests(unittest.TestCase):
    def test_gated_live_stream_delivers_first_delta_before_second_is_available(self):
        from hivo.desktop.protocol import SubmitTurnRequest

        gate = threading.Event()
        provider_blocked = threading.Event()
        second_sent = threading.Event()

        def transport(_url, _method, _headers, request, _timeout):
            self.assertIs(json.loads(request)["stream"], True)
            yield _sse({"role": "assistant", "content": _FIRST})
            provider_blocked.set()
            if not gate.wait(2 * _WAIT):
                raise TimeoutError("test never released the second provider chunk")
            second_sent.set()
            yield _sse({"content": _SECOND}, finish_reason="stop")
            yield _SSE_DONE

        service, sid, _ = self._service_session(transport)
        server = self._serve(service)
        with self._window(server, sid, 0) as window:
            request = SubmitTurnRequest("gated", "Greet me in Arabic", "chat", "auto_safe")
            run_id = service.submit_turn(sid, request)["run_id"]
            try:
                for (event,) in window:
                    if event["type"] in {"message.delta", "message.completed"}:
                        break
                else:
                    self.fail("SSE closed while chunk 2 was gated")
                self.assertEqual(event["type"], "message.delta", "the reply completed before its first delta")
                self.assertEqual(event["payload"]["delta"], _FIRST)
                self.assertEqual(event["run_id"], run_id)
                self.assertTrue(provider_blocked.wait(_WAIT))
                self.assertFalse(second_sent.is_set(), "chunk 2 escaped the closed gate")
            except TimeoutError:
                self.fail("no first delta while chunk 2 was gated")
            finally:
                gate.set()
            tail = self._through_terminal(window, run_id)
        self.assertTrue(second_sent.is_set())
        self.assertEqual([e["payload"]["delta"] for e in tail if e["type"] == "message.delta"], [_SECOND])
        self.assertEqual([e["payload"]["content"] for e in tail if e["type"] == "message.completed"], [_FIRST + _SECOND])

    def test_mid_codepoint_bytes_are_lossless_for_sse_and_ndjson(self):
        meem = "م".encode("utf-8")
        feeds = {
            "openai_compat": _sse({"content": _ARABIC}, finish_reason="stop") + _SSE_DONE,
            "ollama": _ndjson(_ARABIC) + _ndjson(done=True),
        }
        for provider, wire in feeds.items():
            with self.subTest(provider=provider):
                cut = wire.index(meem) + 1
                first, second = wire[:cut], wire[cut:]
                self.assertEqual(first[-1:], meem[:1])
                self.assertEqual(second[:1], meem[1:])
                visible = []

                def transport(*_):
                    yield first
                    self.assertEqual(visible, [], "decoded an incomplete UTF-8 frame")
                    yield second

                result = _client(provider, transport).chat_stream(
                    [{"role": "user", "content": "Reply in Arabic"}], on_text_delta=visible.append,
                )
                self.assertEqual("".join(visible), _ARABIC)
                self.assertEqual(result.content, _ARABIC)
                self.assertNotIn("\ufffd", "".join(visible) + result.content)

    def test_crash_reopen_surfaces_conflict_without_touching_subsequent_user_edit(self):
        from hivo.desktop.runtime_service import MiniHivoDesktopService

        fixture = _fixture_directory(self)
        workspace = fixture / "workspace"
        workspace.mkdir()
        app_data = fixture / "state"
        database = app_data / "state.sqlite3"
        target = workspace / "hello.html"
        candidate = _HTML.encode("utf-8")
        crash = subprocess.run(
            [sys.executable, "-B", "-c", """
import os
from pathlib import Path
import sys
import threading
from hivo.desktop.protocol import SubmitTurnRequest
from hivo.desktop.runtime_service import MiniHivoDesktopService
from hivo.tools import fs_write
from tests.test_redteam_streaming_replay_db import _client, _successful_write_turn

app_data, workspace = map(Path, sys.argv[1:])
write = fs_write.atomic_write_bytes

def crash_after_write(path, data):
    write(path, data)
    if path == workspace / 'hello.html':
        os._exit(73)

fs_write.atomic_write_bytes = crash_after_write
client = _client('openai_compat', lambda url, method, headers, body, timeout: _successful_write_turn(body))
with MiniHivoDesktopService(app_data, worker_client_factory=lambda _: client) as service:
    service.set_provider_settings({'mode': 'local_only'})
    wid = service.open_workspace(str(workspace))['workspace_id']
    sid = service.create_session(wid)['session_id']
    service.submit_turn(sid, SubmitTurnRequest('crash', 'Create hello.html', 'single_file', 'auto_safe'))
    threading.Event().wait(8)
    raise SystemExit('service did not reach the crash seam')
""", str(app_data), str(workspace)],
            env={**os.environ, **_SERVICE_ENV}, cwd=Path.cwd(), capture_output=True, timeout=16,
        )
        self.assertEqual(crash.returncode, 73, crash.stderr.decode("utf-8", errors="replace"))
        self.assertEqual(target.read_bytes(), candidate, "the crashing run did not land its write")
        ((run_id, sid),) = _rows(database, "SELECT run_id, session_id FROM studio_runs")
        ((cursor,),) = _rows(database, "SELECT seq FROM studio_sessions WHERE session_id = ?", (sid,))
        self.assertEqual(_rows(database, "SELECT path, phase, after_sha FROM studio_mutations"), [
            (target.name, "prepared", hashlib.sha256(candidate).hexdigest()),
        ])
        target.write_bytes(_USER_EDIT)
        user_mtime = target.stat().st_mtime_ns

        restarts = []

        def no_restart(*_):
            restarts.append(True)
            raise AssertionError("opening the service must not restart the interrupted provider run")

        with patch.dict(os.environ, _SERVICE_ENV), MiniHivoDesktopService(
            app_data, worker_client_factory=no_restart, orchestrator_client_factory=no_restart,
        ) as reopened:
            snapshot = reopened.get_session(sid)
            self.assertEqual(snapshot["run"]["status"], "failed")
            (diff,) = snapshot["diffs"]
            self.assertIn(diff["state"], ("conflict", "user_modified"))
            self.assertEqual((diff["path"], diff["verified"]), (target.name, False))
            with closing(self._run_events(reopened, sid, cursor, replay=True)) as events:
                resolution = self._through_terminal(events, run_id)
            conflicted = [e["payload"]["path"] for e in resolution if e["type"] == "file.diff.updated"
                          and e["payload"]["state"] in ("conflict", "user_modified")]
            self.assertEqual(conflicted, [target.name])
            self.assertEqual(target.read_bytes(), _USER_EDIT)
        self.assertEqual(_rows(database, "SELECT path, phase FROM studio_mutations"), [(target.name, "user_modified")])
        self.assertEqual(target.read_bytes(), _USER_EDIT)
        self.assertEqual(target.stat().st_mtime_ns, user_mtime)
        self.assertEqual(restarts, [])

    def test_interrupted_tool_arguments_cannot_reach_the_workspace(self):
        from hivo.desktop.protocol import SubmitTurnRequest
        from hivo.tools import fs_write

        tool_schemas = []
        aborted = threading.Event()
        prefix = '{"path": "hello.html", "content": "<h1>Hel'

        def transport(_url, _method, _headers, request, _timeout):
            tool_schemas.extend(json.loads(request)["tools"])
            yield _sse({"content": "Preparing the greeting"})
            yield _tool_call("write_file", prefix)
            aborted.set()
            raise ConnectionResetError("scripted disconnect before the closing arguments and [DONE]")

        service, sid, workspace = self._service_session(transport)
        (workspace / "user.txt").write_bytes(b"Keep these bytes\r\n")
        before = _workspace_files(workspace)
        with (
            closing(self._run_events(service, sid)) as stream,
            patch.object(fs_write, "atomic_write_bytes", wraps=fs_write.atomic_write_bytes) as writes,
        ):
            request = SubmitTurnRequest("aborted", "Create hello.html", "single_file", "auto_safe")
            run_id = service.submit_turn(sid, request)["run_id"]
            events = self._through_terminal(stream, run_id)
            self.assertTrue(aborted.is_set(), "the stream did not reach the torn tool arguments")
            self.assertIn("write_file", [tool["function"]["name"] for tool in tool_schemas])
            self.assertEqual(events[-1]["payload"]["status"], "failed_provider")
            self.assertEqual([event for event in events if event["type"] == "tool.started"], [])
            writes.assert_not_called()
            self.assertEqual(_workspace_files(workspace), before)
            self.assertFalse((workspace / "hello.html").exists())

    def test_concurrent_duplicate_turn_id_creates_one_run_one_message_and_one_write(self):
        from hivo.desktop.protocol import SubmitTurnRequest
        from hivo.tools import fs_write

        clicks = threading.Barrier(3)
        provider_entered = threading.Event()
        release = threading.Event()

        def transport(_url, _method, _headers, request, _timeout):
            provider_entered.set()
            if not release.wait(2 * _WAIT):
                raise TimeoutError("test did not release the reserved run")
            yield from _successful_write_turn(request)

        service, sid, workspace = self._service_session(transport)
        request = SubmitTurnRequest("click", 'Create hello.html that displays "Hello"', "single_file", "auto_safe")

        def submit():
            clicks.wait(timeout=_WAIT)
            return service.submit_turn(sid, request)

        with patch.object(fs_write, "atomic_write_bytes", wraps=fs_write.atomic_write_bytes) as writes:
            calls = [_background(submit) for _ in range(2)]
            try:
                clicks.wait(timeout=_WAIT)
                accepted = [call.result(timeout=_WAIT) for call in calls]
                self.assertTrue(provider_entered.wait(_WAIT), "accepted run did not reach the provider")
                self.assertCountEqual([item["deduplicated"] for item in accepted], [True, False])
                (run_id,) = {item["run_id"] for item in accepted}
                self.assertEqual(service.get_session(sid)["active_run_id"], run_id)
                writes.assert_not_called()
            finally:
                release.set()
            with closing(self._run_events(service, sid)) as events:
                finished = self._through_terminal(events, run_id)
            status = finished[-1]["payload"]
            self.assertEqual(status["status"], "verified", status)
            started_writes = [event for event in finished if event["type"] == "tool.started"
                              and event["payload"]["name"] == "write_file"]
            self.assertEqual(len(started_writes), 1)
            self.assertEqual(_writes_in(workspace, writes), [workspace / "hello.html"])
        self.assertEqual(_rows(service.db_path, "SELECT run_id, client_message_id FROM studio_runs WHERE session_id = ?",
                               (sid,)), [(run_id, "click")])
        user_rows = _rows(service.db_path, """
            SELECT json_extract(body, '$.client_message_id'), json_extract(body, '$.run_id'),
                   json_extract(body, '$.content')
            FROM studio_messages WHERE session_id = ? AND json_extract(body, '$.role') = 'user'
        """, (sid,))
        self.assertEqual(user_rows, [("click", run_id, request.message)])
        self.assertEqual((workspace / "hello.html").read_bytes(), _HTML.encode("utf-8"))

    def _service_session(self, transport):
        from hivo.desktop.runtime_service import MiniHivoDesktopService, _StaticWebVerifier

        fixture = _fixture_directory(self)
        workspace = fixture / "workspace"
        workspace.mkdir()
        client = _client("openai_compat", transport)
        self.enterContext(patch.dict(os.environ, _SERVICE_ENV))
        service = self.enterContext(MiniHivoDesktopService(
            fixture / "state", worker_client_factory=lambda _: client,
            orchestrator_client_factory=lambda _: client, web_verifier=_StaticWebVerifier(),
        ))
        service.set_provider_settings({"mode": "local_only"})
        wid = service.open_workspace(str(workspace))["workspace_id"]
        sid = service.create_session(wid)["session_id"]
        return service, sid, workspace

    def _run_events(self, service, sid, initial=0, *, replay=False):
        deadline = monotonic() + _WAIT
        return service.event_batches(
            sid, initial, ephemeral_after=service.require_session(sid)["seq"] if replay else initial,
            stop=lambda: monotonic() >= deadline, heartbeat=0.05,
        )

    def _through_terminal(self, events, run_id):
        collected = []
        for batch in events:
            collected.extend(batch)
            if any(
                e["run_id"] == run_id and e["type"] == "run.status"
                and e["payload"]["status"] in {"completed", "verified", "already_verified", "failed", "failed_provider", "cancelled"}
                for e in batch
            ):
                return collected
        self.fail(f"No terminal event for {run_id}; saw {[event['type'] for event in collected]}")

    def _serve(self, service):
        from hivo.desktop.http_server import create_server

        server = self.enterContext(create_server(service))
        listener = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        listener.start()
        self.addCleanup(listener.join, _WAIT)
        self.addCleanup(server.shutdown)
        return server

    @contextmanager
    def _window(self, server, sid, after_seq):
        path = f"/api/sessions/{sid}/events?after_seq={after_seq}"
        with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=_WAIT)) as connection:
            connection.request("GET", path, headers={"X-Hivo-Auth-Token": server.auth_token})
            with closing(connection.getresponse()) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers.get_content_type(), "text/event-stream")

                def frames():
                    fields = {}
                    for raw in response:
                        line = raw.rstrip(b"\r\n")
                        if not line:
                            if b"data" in fields:
                                event = json.loads(fields[b"data"])
                                self.assertEqual(int(fields[b"id"]), event["seq"])
                                self.assertEqual(fields[b"event"].decode("ascii"), event["type"])
                                yield [event]
                            fields.clear()
                        elif not line.startswith(b":"):
                            key, _, value = line.partition(b":")
                            fields[key] = value.lstrip(b" ")
                    self.assertNotIn(b"data", fields, "SSE disconnected inside an event frame")

                yield frames()

    def test_two_windows_catch_up_in_the_same_order_without_reexecuting_effects(self):
        from hivo.desktop.protocol import SubmitTurnRequest
        from hivo.tools import ToolBinding

        requests = []
        expected = _FIRST + _SECOND

        def transport(_url, _method, _headers, request, _timeout):
            body = json.loads(request)
            requests.append(body)
            if any(message["role"] == "tool" for message in body["messages"]):
                yield _sse({"content": _FIRST})
                yield _sse({"content": _SECOND}, finish_reason="stop")
            else:
                args = json.dumps({"path": "greeting.txt", "start_line": 1, "end_line": 1})
                yield _tool_call("read_file", args, finish_reason="tool_calls")
            yield _SSE_DONE

        service, sid, workspace = self._service_session(transport)
        (workspace / "greeting.txt").write_bytes(expected.encode("utf-8"))
        before = _workspace_files(workspace)
        server = self._serve(service)
        with (
            self._window(server, sid, 0) as window_one,
            patch.object(ToolBinding, "execute_response", autospec=True, side_effect=ToolBinding.execute_response) as tools,
            patch("subprocess.Popen", side_effect=AssertionError("replay must not launch an install command")) as processes,
        ):
            one_prefix = next(window_one)
            with self._window(server, sid, 0) as window_two:
                two_prefix = next(window_two)
                self.assertEqual(one_prefix, two_prefix)
                self.assertEqual([event["type"] for event in two_prefix], ["session.snapshot"])
                cursor = two_prefix[-1]["seq"]
            accepted = service.submit_turn(sid, SubmitTurnRequest("replay", "Inspect greeting.txt", "inspect", "auto_safe"))
            run_id = accepted["run_id"]
            one = one_prefix + self._through_terminal(window_one, run_id)
            self.assertEqual(one[-1]["payload"]["status"], "completed")
            completed_tools = [event["payload"] for event in one if event["type"] == "tool.completed"]
            self.assertEqual([(tool["name"], tool["ok"]) for tool in completed_tools], [("read_file", True)])
            self.assertEqual([event["payload"]["delta"] for event in one if event["type"] == "message.delta"], [_FIRST, _SECOND])
            self.assertEqual(len(requests), 2)
            tools.assert_called_once()

            with self._window(server, sid, cursor) as reopened:
                missed = self._through_terminal(reopened, run_id)
            self.assertTrue(all(event["seq"] > cursor and not event["ephemeral"] for event in missed))
            two = two_prefix + missed
            one_durable = [event for event in one if not event["ephemeral"]]
            self.assertEqual(two, one_durable)
            for window in (one, two):
                seq = [event["seq"] for event in window]
                self.assertEqual(seq, sorted(set(seq)), "delivery was duplicated or out of order")
                complete = [event for event in window if event["type"] == "message.completed"]
                self.assertEqual([event["payload"]["content"] for event in complete], [expected])
                self.assertEqual([event["run_id"] for event in complete], [run_id])
                self.assertTrue(all(
                    event["payload"]["message_id"] == complete[0]["payload"]["message_id"]
                    for event in window if event["type"] == "message.delta"
                ))

            with closing(service.event_batches(
                sid, two[-1]["seq"], ephemeral_after=two[-1]["seq"], stop=lambda: False, heartbeat=0,
            )) as at_head:
                self.assertEqual(next(at_head), [], "reconnecting at the head replayed a completed turn")
            self.assertEqual(_workspace_files(workspace), before)
            self.assertEqual([m["content"] for m in service.get_session(sid)["messages"]
                              if m["role"] == "assistant"], [expected])
            self.assertEqual(len(requests), 2, "reconnect started another model call")
            tools.assert_called_once()
            processes.assert_not_called()
