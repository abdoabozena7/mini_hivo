"""Provider wire replay and deadline boundaries with scripted transports only."""

from __future__ import annotations

from dataclasses import asdict, replace
from email.message import Message
import io
import json
import pickle
import traceback
import unittest
from unittest import mock
from urllib.error import HTTPError, URLError
from urllib.request import HTTPHandler, HTTPSHandler, Request
from urllib.response import addinfourl

from hivo.providers import (
    EndpointConfig,
    ProviderConfigError,
    ProviderError,
    RawHttpResponse,
    create_client,
    gemini_orchestrator,
    groq_orchestrator,
    ollama_worker,
)

_PROMPT = {"role": "user", "content": "Read the sample."}
_FUNCTION = {"name": "read_file", "arguments": {"path": "sample.txt"}}


def _reply(provider: str, message: dict, reason: str = "stop", **extra: object) -> RawHttpResponse:
    if provider == "ollama":
        body = {"message": message, "done": True, "done_reason": reason, **extra}
    else:
        body = {"choices": [{"message": message, "finish_reason": reason}], **extra}
    return RawHttpResponse(200, json.dumps(body), {})


def _config(provider: str, **kwargs: object) -> EndpointConfig:
    return replace(EndpointConfig(provider, "https://example.invalid", "requested-model"), **kwargs)


class ProviderReplayTests(unittest.TestCase):
    def test_ollama_replays_runner_tool_name_and_native_argument_object(self) -> None:
        transport = mock.Mock(side_effect=[
            _reply("ollama", {"role": "assistant", "tool_calls": [{"function": _FUNCTION}]}),
            _reply("ollama", {"role": "assistant", "content": "sample found"}),
        ])
        client = create_client(ollama_worker(base_url="http://127.0.0.1:11434"), transport=transport)
        first = client.chat([_PROMPT])
        history = [
            _PROMPT,
            first.to_assistant_message(wire_format="ollama"),
            {
                "role": "tool",
                "name": _FUNCTION["name"],
                "tool_call_id": first.tool_calls[0]["id"],
                "content": "sample \N{SNOWMAN}",
            },
        ]
        result = client.chat(history)

        self.assertEqual(result.content, "sample found")
        messages = transport.call_args.args[1]["messages"]
        self.assertEqual(messages[1]["tool_calls"], [{"function": _FUNCTION}])
        self.assertEqual(messages[2], {"role": "tool", "tool_name": "read_file", "content": "sample \N{SNOWMAN}"})
        self.assertEqual(client.serialized_history_chars(history), len(json.dumps(messages, ensure_ascii=False)))
        self.assertEqual(transport.call_count, 2)
        self.assertEqual(first.effective_finish_reason, "tool_calls")
        self.assertTrue(first.raw_tool_calls_valid)

    def test_gemini_only_replays_opaque_signature_on_original_call_and_client(self) -> None:
        signed = " opaque-signature+/= "
        unexpected = "not-for-replay"
        reasoning = "hidden deliberation"
        calls = [
            {
                "id": "signed-id",
                "type": "function",
                "function": {"name": "read_file", "arguments": '{"path":"sample.txt"}'},
                "extra_content": {"google": {"thought_signature": signed, "other": unexpected}},
                "reasoning": reasoning,
            },
            {
                "id": "parallel-id",
                "type": "function",
                "function": {"name": "read_file", "arguments": '{"path":"other.txt"}'},
            },
        ]
        follow_up = _reply("openai_compat", {"role": "assistant", "content": "found both"})
        transport = mock.Mock(side_effect=[
            _reply(
                "openai_compat",
                {"role": "assistant", "content": f"<think>{reasoning}</think>Looking", "tool_calls": calls},
                "tool_calls",
            ),
            follow_up,
        ])
        config = gemini_orchestrator()
        client = create_client(config, api_key="", transport=transport)
        first = client.chat([_PROMPT])
        history = [
            _PROMPT,
            dict(first.to_assistant_message()),
            {"role": "tool", "tool_call_id": "signed-id", "name": "read_file", "content": "sample"},
            {"role": "tool", "tool_call_id": "parallel-id", "name": "read_file", "content": "other"},
        ]
        self.assertEqual(first.tool_calls[0]["function"]["arguments"], _FUNCTION["arguments"])
        self.assertEqual(first.content, "Looking")
        self.assertTrue(first.raw_tool_calls_valid)
        for projection in (repr(first), repr(history), json.dumps(history), json.dumps(asdict(first))):
            self.assertNotIn(signed, projection)
            self.assertNotIn(reasoning, projection)
        self.assertNotIn(signed.encode(), pickle.dumps(history))

        self.assertEqual(client.chat(history).content, "found both")
        replay = transport.call_args.args[1]["messages"]
        wire_chars = client.serialized_history_chars(history)
        self.assertEqual(wire_chars, len(json.dumps(replay, ensure_ascii=False)))
        self.assertGreater(wire_chars, len(json.dumps(history, ensure_ascii=False)))
        self.assertEqual(transport.call_count, 2)
        self.assertEqual(replay[1]["tool_calls"][0]["id"], "signed-id")
        self.assertEqual(json.loads(replay[1]["tool_calls"][0]["function"]["arguments"]), _FUNCTION["arguments"])
        self.assertEqual(replay[1]["tool_calls"][0]["extra_content"], {"google": {"thought_signature": signed}})
        self.assertNotIn("extra_content", replay[1]["tool_calls"][1])
        self.assertEqual([msg["tool_call_id"] for msg in replay[2:]], ["signed-id", "parallel-id"])
        self.assertNotIn(unexpected, json.dumps(replay))
        self.assertNotIn(reasoning, json.dumps(replay))

        other_transport = mock.Mock(return_value=follow_up)
        other_route = replace(config, base_url="https://example.invalid")
        other_client = create_client(other_route, api_key="", transport=other_transport)
        other_client.chat(history)
        self.assertNotIn(signed, json.dumps(other_transport.call_args.args[1]))
        self.assertLess(other_client.serialized_history_chars(history), wire_chars)

    def test_groq_gpt_oss_does_not_send_qwen_reasoning_format(self) -> None:
        for model in ("openai/gpt-oss-20b", "openai/gpt-oss-120b", groq_orchestrator().model):
            with self.subTest(model=model):
                transport = mock.Mock(return_value=_reply("openai_compat", {"role": "assistant", "content": "ok"}))
                config = groq_orchestrator(model, reasoning_effort="high")
                client = create_client(config, api_key="", transport=transport)
                client.chat([_PROMPT], tools=[{"type": "function", "function": {"name": "read_file"}}])
                payload = transport.call_args.args[1]
                self.assertEqual(payload["reasoning_effort"], "high")
                if model == groq_orchestrator().model:
                    self.assertEqual(payload["reasoning_format"], "parsed")
                else:
                    self.assertNotIn("reasoning_format", payload)
                client.chat([_PROMPT], think=False)
                self.assertNotIn("reasoning_effort", transport.call_args.args[1])
        with self.assertRaises(ProviderConfigError):
            groq_orchestrator("openai/gpt-oss-20b", reasoning_effort="none")

    def test_exact_reported_identity_and_truncation_are_not_inferred_from_calls(self) -> None:
        for provider in ("openai_compat", "ollama"):
            with self.subTest(provider=provider):
                transport = mock.Mock(side_effect=[
                    _reply(
                        provider,
                        {"role": "assistant", "tool_calls": [{"function": _FUNCTION}]},
                        "length",
                        model="provider/model-v2:revision",
                    ),
                    _reply(provider, {"content": "no identity metadata"}, model={"invalid": "shape"}),
                ])
                client = create_client(_config(provider), transport=transport)
                truncated = client.chat([_PROMPT])
                self.assertEqual(truncated.model, "provider/model-v2:revision")
                self.assertEqual(truncated.reported_model, "provider/model-v2:revision")
                self.assertEqual(truncated.reported_role, "assistant")
                self.assertTrue(truncated.has_tool_calls())
                self.assertEqual(truncated.effective_finish_reason, "length")
                omitted = client.chat([_PROMPT])
                self.assertEqual(omitted.model, "requested-model")
                self.assertIsNone(omitted.reported_model)
                self.assertIsNone(omitted.reported_role)
                self.assertIsNone(omitted.raw_tool_calls_valid)

    def test_strict_probe_can_distinguish_malformed_wire_calls_from_normalized_calls(self) -> None:
        for call in (
            {"type": "function", "function": {"name": "read_file", "arguments": "{}"}},
            {"id": "call", "function": {"name": "read_file", "arguments": "{}"}},
            {"id": "call", "type": "function", "function": _FUNCTION},
        ):
            with self.subTest(call=call):
                reply = _reply("openai_compat", {"role": "assistant", "tool_calls": [call]}, "tool_calls")
                client = create_client(_config("openai_compat"), transport=mock.Mock(return_value=reply))
                result = client.chat([_PROMPT])
                self.assertTrue(result.has_tool_calls())
                self.assertIs(result.raw_tool_calls_valid, False)

    def test_ollama_explicit_incomplete_done_is_not_stop(self) -> None:
        transport = mock.Mock(return_value=_reply("ollama", {"content": "partial"}, done=False))
        client = create_client(_config("ollama"), transport=transport)
        self.assertEqual(client.chat([_PROMPT]).effective_finish_reason, "incomplete")


class ProviderDeadlineTests(unittest.TestCase):
    def test_timeout_without_expired_run_budget_can_retry(self) -> None:
        for provider, failure in (
            ("openai_compat", URLError(TimeoutError("do not echo transport details"))),
            ("ollama", TimeoutError("do not echo transport details")),
        ):
            with self.subTest(provider=provider):
                clock = mock.Mock(return_value=100.0)
                transport = mock.Mock(side_effect=[
                    failure,
                    _reply(provider, {"role": "assistant", "content": "recovered"}),
                ])
                sleep = mock.Mock()
                client = create_client(
                    _config(provider, max_retries=1, timeout_sec=60.0, retry_backoff_sec=25.0),
                    transport=transport,
                    sleep_fn=sleep,
                )
                with mock.patch("hivo.providers.clients.time.monotonic", clock):
                    self.assertEqual(client.chat([_PROMPT], deadline_monotonic=105.0).content, "recovered")

                self.assertEqual([call.args[3] for call in transport.call_args_list], [5.0, 5.0])
                sleep.assert_called_once()
                self.assertLess(sleep.call_args.args[0], 5.0)

    def test_timeout_reading_http_error_body_is_typed_closed_and_secret_safe(self) -> None:
        class ErrorBody(io.BytesIO):
            def read(self, *args: object) -> bytes:
                raise TimeoutError("private echoed credential")

        for provider in ("openai_compat", "ollama"):
            with self.subTest(provider=provider):
                body = ErrorBody()
                failure = HTTPError("https://example.invalid", 503, "not available", Message(), body)
                client = create_client(_config(provider, max_retries=0))
                with mock.patch("hivo.providers.clients.urlopen", side_effect=failure):
                    with self.assertRaises(ProviderError) as caught:
                        client.chat([_PROMPT])
                self.assertEqual(caught.exception.provider_type, provider)
                self.assertTrue(caught.exception.retryable)
                self.assertFalse(caught.exception.deadline_exceeded)
                self.assertIn("timed out", str(caught.exception))
                self.assertNotIn("private echoed credential", "".join(traceback.format_exception(caught.exception)))
                self.assertTrue(body.closed)

    def test_late_response_or_transport_failure_is_a_nonretryable_deadline_error(self) -> None:
        for provider in ("openai_compat", "ollama"):
            for outcome in ("success", "rate_limit", "timeout"):
                with self.subTest(provider=provider, outcome=outcome):
                    now = [100.0]

                    def post(*args: object) -> RawHttpResponse:
                        now[0] = 105.0
                        if outcome == "timeout":
                            raise TimeoutError("private detail")
                        if outcome == "rate_limit":
                            return RawHttpResponse(429, "private detail", {"retry-after": "5"})
                        return _reply(provider, {"role": "assistant", "content": "too late"})

                    transport = mock.Mock(side_effect=post)
                    sleep = mock.Mock()
                    client = create_client(_config(provider, max_retries=2), transport=transport, sleep_fn=sleep)
                    with mock.patch("hivo.providers.clients.time.monotonic", side_effect=lambda: now[0]):
                        with self.assertRaises(ProviderError) as caught:
                            client.chat([_PROMPT], deadline_monotonic=105.0)
                    self.assertEqual(caught.exception.provider_type, provider)
                    self.assertTrue(caught.exception.deadline_exceeded)
                    self.assertFalse(caught.exception.retryable)
                    self.assertNotIn("private detail", str(caught.exception))
                    transport.assert_called_once()
                    sleep.assert_not_called()

    def test_http_failure_does_not_echo_response_data(self) -> None:
        for provider in ("openai_compat", "ollama"):
            for status, body in ((401, "server echoed a credential"), (200, '{"error":"server echoed a credential"}')):
                with self.subTest(provider=provider, status=status):
                    transport = mock.Mock(return_value=RawHttpResponse(status, body, {}))
                    client = create_client(_config(provider), transport=transport)
                    with self.assertRaises(ProviderError) as caught:
                        client.chat([_PROMPT])
                    self.assertEqual(caught.exception.status_code, status)
                    self.assertNotIn("server echoed a credential", str(caught.exception))
                    transport.assert_called_once()

    def test_literal_loopback_neither_uses_a_proxy_nor_follows_redirects(self) -> None:
        attempts: list[str] = []

        def fake_http_open(_handler: HTTPHandler, request: Request) -> addinfourl:
            attempts.append(request.host)
            self.assertEqual(request.host, "127.0.0.1:11434")
            headers = Message()
            headers["Location"] = "https://example.invalid/redirected"
            reply = addinfourl(io.BytesIO(), headers, request.full_url, 302)
            reply.msg = "Found"
            return reply

        with (
            mock.patch("urllib.request.getproxies", return_value={"http": "http://example.invalid"}),
            mock.patch("urllib.request.proxy_bypass", return_value=False),
            mock.patch.object(HTTPHandler, "http_open", autospec=True, side_effect=fake_http_open),
            mock.patch.object(HTTPSHandler, "https_open", side_effect=AssertionError("followed redirect")),
        ):
            client = create_client(ollama_worker(base_url="http://127.0.0.1:11434"))
            with self.assertRaises(ProviderError) as caught:
                client.chat([_PROMPT])
        self.assertEqual(caught.exception.status_code, 302)
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(attempts, ["127.0.0.1:11434"])
