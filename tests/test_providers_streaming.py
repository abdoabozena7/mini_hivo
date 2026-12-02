from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from threading import Event, Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from hivo.providers import (
    EndpointConfig,
    ProviderError,
    ProviderStreamInterruptedError,
    TokenUsage,
    create_client,
    probe_endpoint_health,
)


_MESSAGES = [{"role": "user", "content": "Controlled streaming fixture."}]
_DONE = b"data: [DONE]\n\n"


def _json(body):
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def _sse(body):
    return b"data: " + _json(body) + b"\r\n\r\n"


def _delta(*, finish=None, **fields):
    return _sse({"choices": [{"index": 0, "finish_reason": finish, "delta": fields}]})


def _ollama(*, done=False, **fields):
    return _json({"message": fields, "done": done}) + b"\n"


def _config(provider="openai_compat", **kwargs):
    return EndpointConfig(provider, "http://example.invalid/v1", "fixture-model", **kwargs)


class ProviderStreamingTests(unittest.TestCase):
    def test_text_callback_runs_before_transport_can_yield_second_chunk(self):
        first = Event()
        gate = Event()
        visible = []

        def transport(*_):
            yield _delta(content="Hello ")
            if not gate.wait(5):
                raise AssertionError("the first chunk was not emitted progressively")
            yield _delta(content="world", finish="stop") + _DONE

        def on_text(text):
            visible.append(text)
            first.set()

        client = create_client(_config(), stream_transport=transport)
        with ThreadPoolExecutor(max_workers=1) as pool:
            reply = pool.submit(client.chat_stream, _MESSAGES, on_text_delta=on_text)
            try:
                self.assertTrue(first.wait(3))
                self.assertEqual(visible, ["Hello "])
                self.assertFalse(reply.done())
            finally:
                gate.set()
            self.assertEqual(reply.result(timeout=3).content, "Hello world")
        self.assertEqual(visible, ["Hello ", "world"])

    def test_split_utf8_codepoint_and_line_delimiters_are_lossless(self):
        meem = "\N{ARABIC LETTER MEEM}"
        for provider, reply in (
            ("openai_compat", _delta(content=meem, finish="stop") + _DONE),
            ("ollama", _ollama(content=meem) + b'{"done":true}'),
        ):
            with self.subTest(provider=provider):
                split = reply.index(b"\xd9\x85") + 1
                chunks = [reply[:split], *(bytes([byte]) for byte in reply[split:])]
                emitted = []
                client = create_client(_config(provider), stream_transport=lambda *_: iter(chunks))
                result = client.chat_stream(_MESSAGES, on_text_delta=emitted.append)
                self.assertEqual(emitted, [meem])
                self.assertEqual(result.content, meem)
                self.assertNotIn("\ufffd", result.content)

    def test_split_think_tags_and_separate_reasoning_never_reach_visible_text(self):
        for provider, reply in (
            ("openai_compat", [_delta(content="<thi"), _delta(content="nk>secret</th", reasoning_content="hidden"),
                               _delta(content="ink>Hello", finish="stop"), _DONE]),
            ("ollama", [_ollama(content="<THI"), _ollama(content="NK>secret</tH", thinking="hidden"),
                        _ollama(content="iNk>Hello"), _ollama(done=True)]),
        ):
            with self.subTest(provider=provider):
                visible = []
                client = create_client(_config(provider), stream_transport=lambda *_: iter(reply))
                result = client.chat_stream(_MESSAGES, on_text_delta=visible.append)
                self.assertEqual(visible, ["Hello"])
                self.assertEqual(result.content, "Hello")
                self.assertEqual(result.reasoning_chars, len("secrethidden"))

    def test_clean_completion_flushes_literal_suffixes_but_not_open_reasoning(self):
        for provider, frame, end in (
            ("openai_compat", _delta, _delta(finish="stop") + _DONE),
            ("ollama", _ollama, _ollama(done=True)),
        ):
            for text, progressive, expected, hidden in (
                ("a <", "a ", "a <", ""),
                ("<div", "<div", "<div", ""),
                ("a <THI", "a ", "a <THI", ""),
                ("a<think>secret</th", "a", "a", "secret</th"),
            ):
                with self.subTest(provider=provider, text=text):
                    emitted = []

                    def transport(*_):
                        yield frame(content=text)
                        self.assertEqual("".join(emitted), progressive)
                        yield end

                    client = create_client(_config(provider), stream_transport=transport)
                    result = client.chat_stream(_MESSAGES, on_text_delta=emitted.append)
                    self.assertEqual("".join(emitted), expected)
                    self.assertEqual(result.content, expected)
                    self.assertEqual(result.reasoning_chars, len(hidden))

    def test_interleaved_openai_tool_calls_are_assembled_in_index_order_with_final_usage(self):
        parts = [
            _delta(role="assistant", tool_calls=[
                {"index": 1, "id": "call_b", "function": {"name": "inspect", "arguments": "{"}},
                {"index": 0, "id": "call_", "type": "function",
                 "function": {"name": "read_", "arguments": '{"path":'}},
            ]),
            _delta(tool_calls=[
                {"index": 0, "id": "a", "function": {"name": "file", "arguments": '"a.txt"}'}},
                {"index": 1, "function": {"arguments": "}"}},
            ], finish="tool_calls"),
            _sse({"choices": [], "model": "reported-id", "usage": {
                "prompt_tokens": 9, "completion_tokens": 5, "total_tokens": 14,
                "completion_tokens_details": {"reasoning_tokens": 2},
                "prompt_tokens_details": {"cached_tokens": 4},
            }}),
            _DONE,
        ]
        captured = []

        def transport(url, method, headers, body, timeout):
            captured.append((url, method, headers, json.loads(body), timeout))
            return iter(parts)

        schema = {"type": "object"}
        cfg = _config(timeout_sec=7)
        visible = []
        result = create_client(cfg, api_key="fixture-key", stream_transport=transport).chat_stream(
            _MESSAGES, response_schema=schema, max_tokens=123, temperature=0.25, on_text_delta=visible.append,
        )
        url, method, headers, payload, timeout = captured[0]
        self.assertEqual((url, method, timeout), (f"{cfg.base_url}/chat/completions", "POST", 7))
        self.assertEqual(headers["Authorization"], "Bearer fixture-key")
        self.assertTrue(payload["stream"])
        self.assertTrue(payload["stream_options"]["include_usage"])
        self.assertEqual(payload["response_format"]["json_schema"]["schema"], schema)
        self.assertEqual((payload["max_tokens"], payload["temperature"]), (123, 0.25))
        self.assertEqual(visible, [])
        self.assertEqual(result.usage, TokenUsage(9, 5, 14, reasoning_tokens=2, cached_tokens=4))
        self.assertEqual((result.reported_model, result.reported_role), ("reported-id", "assistant"))
        self.assertTrue(result.raw_tool_calls_valid)
        self.assertEqual(result.effective_finish_reason, "tool_calls")
        self.assertEqual([(call["id"], call["function"]) for call in result.tool_calls], [
            ("call_a", {"name": "read_file", "arguments": {"path": "a.txt"}}),
            ("call_b", {"name": "inspect", "arguments": {}}),
        ])

    def test_ollama_accumulates_native_calls_and_reports_final_usage(self):
        first = {"function": {"index": 0, "name": "read_file", "arguments": {"path": "a.txt"}}}
        second = {"function": {"index": 0, "name": "inspect", "arguments": {}}}
        parts = [
            _ollama(role="assistant", tool_calls=[first]),
            _ollama(tool_calls=[second]),
            b'{"model":"worker:reported","done":true,"done_reason":"stop","prompt_eval_count":11,"eval_count":3}',
        ]
        client = create_client(_config("ollama"), stream_transport=lambda *_: iter(parts))
        result = client.chat_stream(_MESSAGES, on_text_delta=lambda _: self.fail("tool call emitted as text"))
        self.assertEqual(result.usage, TokenUsage(11, 3, 14))
        self.assertEqual(result.reported_model, "worker:reported")
        self.assertEqual(result.finish_reason, "stop")
        self.assertEqual(result.effective_finish_reason, "tool_calls")
        self.assertEqual([call["id"] for call in result.tool_calls], ["call_1", "call_2"])
        self.assertEqual([call["function"]["arguments"] for call in result.tool_calls], [{"path": "a.txt"}, {}])

    def test_invalid_or_uncommitted_tool_calls_never_return_a_response(self):
        valid = {"index": 0, "id": "valid", "function": {"name": "inspect", "arguments": "{}"}}
        for args, finish, end in (
            ('{"path":', "tool_calls", _DONE),
            ('{"path":', None, _DONE),
            ('[1]', "tool_calls", _DONE),
            ('{"value":NaN}', "tool_calls", _DONE),
            ('{"path":"a.txt","path":"b.txt"}', "tool_calls", _DONE),
            ('{}', "length", _DONE),
            ('{}', "tool_calls", b""),
            ('{}', "tool_calls", b"data: [DONE]"),
            ('{}', "tool_calls", b"data: [DONE]\n"),
        ):
            with self.subTest(args=args, finish=finish, end=end):
                second = {"index": 1, "id": "second", "function": {"name": "inspect", "arguments": args}}
                choice = {"index": 0, "delta": {"tool_calls": [valid, second]}}
                if finish is not None:
                    choice["finish_reason"] = finish
                chunks = [_delta(content="Visible"), _sse({"choices": [choice]}), end]
                client = create_client(_config(), stream_transport=lambda *_: iter(chunks))
                with self.assertRaises(ProviderStreamInterruptedError) as caught:
                    client.chat_stream(_MESSAGES)
                self.assertEqual(caught.exception.partial_text, "Visible")
                self.assertFalse(hasattr(caught.exception, "tool_calls"))
        for done, arguments in ((False, {}), (True, "{\"path\":")):
            with self.subTest(done=done, arguments=arguments):
                chunk = _ollama(done=done, tool_calls=[{"function": {"name": "inspect", "arguments": arguments}}])
                client = create_client(_config("ollama"), stream_transport=lambda *_: iter([chunk]))
                with self.assertRaises(ProviderStreamInterruptedError):
                    client.chat_stream(_MESSAGES)

    def test_openai_length_finish_is_not_a_clean_completion(self):
        wire = _delta(content="Visible<", finish="length") + _DONE
        client = create_client(_config(), stream_transport=lambda *_: iter([wire]))
        emitted = []
        with self.assertRaises(ProviderStreamInterruptedError) as caught:
            client.chat_stream(_MESSAGES, on_text_delta=emitted.append)
        self.assertEqual(caught.exception.partial_text, "Visible")
        self.assertEqual(emitted, ["Visible"])

    def test_midstream_cancellation_closes_transport_before_another_read(self):
        cancel = Event()
        closed = Event()

        def transport(*_):
            try:
                yield _delta(content="Visible<think>private")
                self.fail("transport advanced after cancellation")
            finally:
                closed.set()

        client = create_client(_config(), stream_transport=transport)
        with self.assertRaises(ProviderStreamInterruptedError) as caught:
            client.chat_stream(_MESSAGES, cancel_event=cancel, on_text_delta=lambda _: cancel.set())
        self.assertEqual(caught.exception.partial_text, "Visible")
        self.assertTrue(closed.is_set())
        self.assertFalse(caught.exception.retryable)

    def test_midstream_error_does_not_retry_or_echo_provider_details(self):
        for error in ("json", "raw-json", "reset"):
            with self.subTest(error=error):
                attempts = []
                visible = []

                def transport(*_):
                    attempts.append(1)
                    yield _delta(content="Visible")
                    if error == "reset":
                        raise ConnectionResetError("private error detail")
                    body = {"error": {"message": "private error detail"}}
                    yield (_json(body) + b"\n" if error == "raw-json" else _sse(body)) + _DONE

                client = create_client(_config(max_retries=2), stream_transport=transport)
                with self.assertRaises(ProviderStreamInterruptedError) as caught:
                    client.chat_stream(_MESSAGES, on_text_delta=visible.append)
                self.assertEqual(attempts, [1])
                self.assertEqual(visible, ["Visible"])
                self.assertEqual(caught.exception.partial_text, "Visible")
                self.assertNotIn("private error detail", str(caught.exception))

    def test_callback_provider_failure_does_not_retry_a_visible_stream(self):
        def fail_request(*_):
            raise ConnectionResetError("nested startup failure")

        nested = create_client(_config(max_retries=0), stream_transport=fail_request)
        for provider, frame in (("openai_compat", _delta), ("ollama", _ollama)):
            with self.subTest(provider=provider):
                attempts, emitted, sleeps = [], [], []

                def transport(*_):
                    attempts.append(provider)
                    yield frame(content="Visible")

                def on_text(text):
                    emitted.append(text)
                    nested.chat_stream(_MESSAGES)

                client = create_client(
                    _config(provider, max_retries=1), stream_transport=transport, sleep_fn=sleeps.append,
                )
                with self.assertRaises(ProviderError) as caught:
                    client.chat_stream(_MESSAGES, on_text_delta=on_text)
                self.assertTrue(caught.exception.retryable)
                self.assertEqual(attempts, [provider])
                self.assertEqual(emitted, ["Visible"])
                self.assertEqual(sleeps, [])

    def test_retryable_http_startup_failure_retries_without_duplicate_text(self):
        attempts = []
        sleeps = []
        visible = []

        def transport(url, *_):
            attempts.append(url)
            if len(attempts) == 1:
                raise HTTPError(url, 429, "fixture", {"Retry-After": "2"}, None)
            yield _delta(content="Recovered", finish="stop") + _DONE

        client = create_client(_config(max_retries=1), stream_transport=transport, sleep_fn=sleeps.append)
        self.assertEqual(client.chat_stream(_MESSAGES, on_text_delta=visible.append).content, "Recovered")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(sleeps, [2.0])
        self.assertEqual(visible, ["Recovered"])

    def test_deadline_is_checked_after_a_read_before_late_content_is_emitted(self):
        clock = [100.0]
        visible = []
        timeouts = []

        def transport(_url, _method, _headers, _body, timeout):
            timeouts.append(timeout)
            yield _delta(content="Visible")
            clock[0] = 106.0
            yield _delta(content=" Too late", finish="stop") + _DONE

        client = create_client(_config(), stream_transport=transport)
        with patch("hivo.providers.clients.time.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaises(ProviderStreamInterruptedError) as caught:
                client.chat_stream(_MESSAGES, on_text_delta=visible.append, deadline_monotonic=105.0)
        self.assertEqual(timeouts, [5.0])
        self.assertEqual(visible, ["Visible"])
        self.assertEqual(caught.exception.partial_text, "Visible")
        self.assertTrue(caught.exception.deadline_exceeded)

    def test_default_http_routes_stream_and_probe_without_external_providers(self):
        requests = []
        gate = Event()
        observed = Event()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.command, self.path, payload["stream"]))
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.end_headers()
                self.wfile.write(_ollama(content="First"))
                self.wfile.flush()
                if gate.wait(5):
                    self.wfile.write(_ollama(content=" second", done=True))

            def do_GET(self):
                requests.append((self.command, self.path, self.headers.get("Authorization")))
                if self.path == "/api/tags":
                    body = {"models": [{"name": "listed:latest"}]}
                elif self.path == "/v1/models" and self.headers.get("Authorization") == "Bearer fixture-key":
                    body = {"data": []}
                else:
                    self.send_error(401)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(_json(body))

            def log_message(self, *_):
                pass

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{server.server_port}"
                local = EndpointConfig("ollama", base_url, "listed", timeout_sec=4)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    reply = pool.submit(create_client(local).chat_stream, _MESSAGES,
                                        on_text_delta=lambda _: observed.set())
                    try:
                        self.assertTrue(observed.wait(3), "the real HTTP read buffered until EOF")
                        self.assertFalse(reply.done())
                    finally:
                        gate.set()
                    self.assertEqual(reply.result(timeout=3).content, "First second")
                self.assertTrue(probe_endpoint_health(local)["ok"])
                missing = probe_endpoint_health(EndpointConfig("ollama", base_url, "not-listed"))
                self.assertFalse(missing["ok"])
                self.assertIs(missing["model_present"], False)
                cloud = EndpointConfig("openai_compat", f"{base_url}/v1", "fixture", api_key_env="STREAM_TEST_KEY")
                with patch.dict("os.environ", {"STREAM_TEST_KEY": "fixture-key", "no_proxy": "127.0.0.1"}):
                    self.assertTrue(probe_endpoint_health(cloud)["ok"])
                with patch.dict("os.environ", {"STREAM_TEST_KEY": "invalid-fixture-key", "no_proxy": "127.0.0.1"}):
                    refused = probe_endpoint_health(cloud)
                self.assertFalse(refused["ok"])
                self.assertEqual(refused["status_code"], 401)
                self.assertNotIn("invalid-fixture-key", repr(refused))
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(requests, [
            ("POST", "/api/chat", True), ("GET", "/api/tags", None), ("GET", "/api/tags", None),
            ("GET", "/v1/models", "Bearer fixture-key"), ("GET", "/v1/models", "Bearer invalid-fixture-key"),
        ])


if __name__ == "__main__":
    unittest.main()
