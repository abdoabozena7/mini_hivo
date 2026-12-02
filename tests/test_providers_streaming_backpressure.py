import json
import unittest

from hivo.providers import EndpointConfig, ModelResponse, ProviderStreamInterruptedError, create_client


_CONFIG = EndpointConfig("openai_compat", "http://example.invalid/v1", "fixture-model", max_retries=0)
_MESSAGES = [{"role": "user", "content": "Controlled one-byte SSE fixture."}]
_DONE = b"data: [DONE]\r\n\r\n"


def _sse_delta(*, finish_reason: str | None = None, **delta: object) -> bytes:
    body = {"choices": [{"index": 0, "finish_reason": finish_reason, "delta": delta}]}
    return b"data: " + json.dumps(body, ensure_ascii=False).encode("utf-8") + b"\r\n\r\n"


def _byte_chunks(wire: bytes) -> list[bytes]:
    return [wire[i:i + 1] for i in range(len(wire))]


def _chat_bytewise(wire: bytes, emitted: list[str]) -> ModelResponse:
    client = create_client(_CONFIG, stream_transport=lambda *_: iter(_byte_chunks(wire)))
    return client.chat_stream(_MESSAGES, on_text_delta=emitted.append)


class StreamingBackpressureAuditTests(unittest.TestCase):
    def test_one_byte_sse_emits_arabic_and_emoji_without_buffering_or_leaking_think(self):
        before, after = "مرحبًا 🐝", " — أهلًا 👩🏽‍💻"
        first = _sse_delta(content=before + "<thi")
        hidden = _sse_delta(content="nk>hid") + _sse_delta(content="den</th")
        last = _sse_delta(content="ink>" + after, finish_reason="stop")
        wire = first + hidden + last + _DONE
        checkpoints = (len(first), len(first) + len(hidden))
        emitted: list[str] = []

        def transport(*_):
            for offset, chunk in enumerate(_byte_chunks(wire)):
                if offset in checkpoints:
                    self.assertEqual("".join(emitted), before)
                yield chunk

        result = create_client(_CONFIG, stream_transport=transport).chat_stream(
            _MESSAGES, on_text_delta=emitted.append,
        )
        self.assertEqual("".join(emitted), before + after)
        self.assertEqual(result.content, before + after)
        self.assertEqual(result.reasoning_chars, len("hidden"))

    def test_unclosed_think_is_hidden_at_completion_or_abrupt_eof(self):
        prefix, hidden = "مرحبًا 🐝", "hidden تفاصيل 🔒"
        wire = _sse_delta(content=prefix + "<think>") + _sse_delta(content=hidden, finish_reason="stop")

        for completed in (True, False):
            with self.subTest(completion_marker=completed):
                emitted: list[str] = []
                if completed:
                    result = _chat_bytewise(wire + _DONE, emitted)
                    self.assertEqual(result.content, prefix)
                    self.assertEqual(result.reasoning_chars, len(hidden))
                else:
                    with self.assertRaises(ProviderStreamInterruptedError) as caught:
                        _chat_bytewise(wire, emitted)
                    self.assertEqual(caught.exception.partial_text, prefix)
                    self.assertNotIn(hidden, str(caught.exception))
                self.assertEqual("".join(emitted), prefix)

    def test_one_byte_tool_arguments_assemble_only_if_complete(self):
        arguments = {"text": 'مرحبًا "🐝"\n', "options": {"markers": [False, 2, None]}}
        # ASCII escaping allows one argument byte per SSE event, even inside Unicode escapes.
        serialized = json.dumps(arguments, ensure_ascii=True, separators=(",", ":"))
        start = _sse_delta(role="assistant", tool_calls=[{
            "index": 0, "id": "call_bytewise", "type": "function", "function": {"name": "echo_text"},
        }])
        end = _sse_delta(finish_reason="tool_calls") + _DONE

        for complete in (True, False):
            with self.subTest(complete_arguments=complete):
                fragments = serialized if complete else serialized[:-1]
                wire = start + b"".join(
                    _sse_delta(tool_calls=[{"index": 0, "function": {"arguments": fragment}}])
                    for fragment in fragments
                ) + end
                emitted: list[str] = []
                if complete:
                    result = _chat_bytewise(wire, emitted)
                    self.assertEqual(result.content, "")
                    self.assertEqual(result.tool_calls, ({
                        "id": "call_bytewise", "type": "function",
                        "function": {"name": "echo_text", "arguments": arguments},
                    },))
                else:
                    with self.assertRaises(ProviderStreamInterruptedError) as caught:
                        _chat_bytewise(wire, emitted)
                    self.assertEqual(caught.exception.partial_text, "")
                    self.assertFalse(hasattr(caught.exception, "tool_calls"))
                self.assertEqual(emitted, [])


if __name__ == "__main__":
    unittest.main()
