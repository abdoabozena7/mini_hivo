"""Controlled capability probes using real clients with scripted HTTP replies."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import unittest
from unittest.mock import patch

from hivo.providers import EndpointConfig, RawHttpResponse, create_client, ollama_worker
from scripts import probe_hybrid_models as probe


_LOCAL_MODEL = "fixture-worker:requested"
_CLOUD_MODEL = "fixture-orchestrator"
_MANIFEST = "probe_manifest.txt"
_NEXT_FILE = "answer-a1b2c3d4.txt"
_RECEIPT = "probe-e5f6a7b8"
_RESULT = json.dumps({"receipt": _RECEIPT})
_ABSENT = object()


def _reply(
    provider, *, content="", path=None, call_id="native-id",
    role="assistant", finish="stop", thinking="", model=None,
):
    message = {"content": content}
    if role is not _ABSENT:
        message["role"] = role
    if path is not None:
        arguments = {"path": path}
        call = {"function": {"name": "read_file", "arguments": arguments}}
        if provider == "openai_compat":
            call.update(id=call_id, type="function")
            call["function"]["arguments"] = json.dumps(arguments)
        message["tool_calls"] = [call]
    if provider == "ollama":
        return {
            "message": message,
            "done": finish != "", "done_reason": finish,
            **({"model": model or _LOCAL_MODEL} if model is not _ABSENT else {}),
        }
    if thinking:
        message["reasoning_content"] = thinking
    return {
        "model": model or _CLOUD_MODEL,
        "choices": [{"message": message, "finish_reason": finish}],
    }


def _tool_observation(path, content):
    envelope = {
        "data": {"content": content, "path": path},
        "error": None, "error_code": None, "hint": None, "ok": True, "truncated": False,
    }
    return (
        '<tool_observation tool="read_file" untrusted_data="true">\n'
        f"{json.dumps(envelope, sort_keys=True)}\n</tool_observation>"
    )


class TestCapabilityProbe(unittest.TestCase):
    @staticmethod
    def _invoke(action, replies):
        requests = []
        scripted = iter(replies)

        def transport(url, payload, headers, timeout):
            requests.append((url, payload, headers))
            return RawHttpResponse(200, json.dumps(next(scripted)), {})

        def offline_client(cfg):
            if cfg.api_key_env is not None:
                raise AssertionError("an offline probe must not read credentials")
            return create_client(cfg, transport=transport)

        stdout = StringIO()
        with (
            patch.object(probe, "create_client", side_effect=offline_client),
            patch.dict("os.environ", {"OLLAMA_BASE_URL": "http://127.0.0.1:11434"}),
            patch("secrets.token_hex", side_effect=["a1b2c3d4", "e5f6a7b8"]),
            redirect_stdout(stdout),
        ):
            result = action()
        return result, requests, stdout.getvalue()

    def test_native_reads_use_exact_dependent_wire_replay_then_stop(self):
        cloud_cfg = EndpointConfig("openai_compat", "https://example.invalid/v1", _CLOUD_MODEL, think=True)
        signature = {"google": {"thought_signature": " fixture-only-token+/= "}}
        for provider in ("ollama", "openai_compat"):
            with self.subTest(provider=provider):
                local = provider == "ollama"
                finish = "stop" if local else "tool_calls"
                first = _reply(
                    provider, path=_MANIFEST, content="Reading manifest.", call_id="read-97",
                    finish=finish, thinking="synthetic reasoning not for replay",
                )
                second = _reply(
                    provider, path=_NEXT_FILE, content="Reading answer.", call_id="read-48", finish=finish,
                )
                final = _reply(provider, content=_RESULT)
                if local:
                    with patch.object(probe, "load_dotenv") as dotenv, patch(
                        "sys.argv", ["probe", "--local-only", "--worker-model", _LOCAL_MODEL],
                    ):
                        result, requests, output = self._invoke(probe.main, [first, second, final])
                    self.assertEqual(result, 0, output)
                    dotenv.assert_not_called()
                    expected_url = "http://127.0.0.1:11434/api/chat"
                else:
                    first["choices"][0]["message"]["tool_calls"][0]["extra_content"] = signature
                    basic = _reply(provider, content="391", thinking="synthetic arithmetic reasoning")
                    result, requests, output = self._invoke(
                        lambda: probe.probe_cloud(cloud_cfg), [basic, first, second, final],
                    )
                    self.assertTrue(result, output)
                    self.assertNotIn("tools", requests.pop(0)[1])
                    expected_url = "https://example.invalid/v1/chat/completions"

                self.assertEqual(len(requests), 3)
                self.assertTrue(all(url == expected_url and not headers for url, _, headers in requests))
                initial, follow_up, stop = [payload for _, payload, _ in requests]
                self.assertEqual([msg["role"] for msg in initial["messages"]], ["system", "user"])
                self.assertNotIn(_NEXT_FILE, json.dumps(initial))
                self.assertNotIn(_RECEIPT, json.dumps(follow_up))
                self.assertNotIn(_RECEIPT, json.dumps(stop.get("format" if local else "response_format")))
                self.assertEqual(
                    [tool["function"]["name"] for tool in initial["tools"]], ["read_file"],
                )
                self.assertEqual(follow_up["tools"], initial["tools"])
                self.assertEqual(stop["tools"], initial["tools"])
                for payload in (initial, follow_up, stop):
                    self.assertEqual(payload["model"], _LOCAL_MODEL if local else _CLOUD_MODEL)
                    if local:
                        self.assertIs(payload["think"], False)

                history = list(initial["messages"])
                for payload, path, value, text, call_id in (
                    (follow_up, _MANIFEST, _NEXT_FILE, "Reading manifest.", "read-97"),
                    (stop, _NEXT_FILE, _RECEIPT, "Reading answer.", "read-48"),
                ):
                    function = {"name": "read_file", "arguments": {"path": path}}
                    call = {"function": function}
                    tool = {"role": "tool", "content": _tool_observation(path, value)}
                    if local:
                        tool["tool_name"] = "read_file"
                    else:
                        function["arguments"] = json.dumps({"path": path})
                        call.update(id=call_id, type="function")
                        if path == _MANIFEST:
                            call["extra_content"] = signature
                        tool.update(name="read_file", tool_call_id=call_id)
                    history += [{"role": "assistant", "content": text, "tool_calls": [call]}, tool]
                    self.assertEqual(payload["messages"], history)

                schema = stop["format"] if local else stop["response_format"]["json_schema"]["schema"]
                self.assertEqual(schema["required"], ["receipt"])
                self.assertIs(schema["additionalProperties"], False)

    def test_local_rejects_missing_role_and_model_mismatch_even_with_a_native_call(self):
        cfg = ollama_worker(model=_LOCAL_MODEL)
        for fields, error_code in (
            ({"role": _ABSENT}, "ASSISTANT_ROLE_MISSING"),
            ({"role": "user"}, "ASSISTANT_ROLE_MISSING"),
            ({"model": _ABSENT}, "MODEL_MISMATCH"),
            ({"model": "another-worker"}, "MODEL_MISMATCH"),
        ):
            with self.subTest(fields=fields):
                reply = _reply("ollama", path=_MANIFEST, **fields)
                accepted, requests, output = self._invoke(lambda: probe.probe_local(cfg), [reply])
                self.assertFalse(accepted, output)
                self.assertIn(f"CapabilityProbeError: {error_code}", output)
                self.assertEqual(len(requests), 1)

    def test_local_rejects_skipped_or_wrong_reads_and_invalid_terminal_replies(self):
        cfg = ollama_worker(model=_LOCAL_MODEL, think=True)
        first = _reply("ollama", path=_MANIFEST)
        second = _reply("ollama", path=_NEXT_FILE)
        outside_range = _reply("ollama", path=_MANIFEST)
        outside_range["message"]["tool_calls"][0]["function"]["arguments"]["start_line"] = 2
        for replies, error_code in (
            ([outside_range], "TOOL_RESULT_INVALID"),
            ([first, _reply("ollama", content=_RESULT)], "NATIVE_CALL_INVALID"),
            ([first, first], "NATIVE_CALL_INVALID"),
            ([first, second, _reply("ollama")], "STRUCTURED_OUTPUT_INVALID"),
            ([first, second, _reply("ollama", content='{"receipt":"wrong"}')], "OUTPUT_MISMATCH"),
            ([first, second, _reply("ollama", content=f'{{"receipt":"wrong","receipt":"{_RECEIPT}"}}')],
             "STRUCTURED_OUTPUT_INVALID"),
            ([first, second, _reply("ollama", content='{"receipt":"wrong","extra":true}')],
             "STRUCTURED_OUTPUT_INVALID"),
            ([first, second, _reply("ollama", content=_RESULT, finish="length")], "STOP_NOT_OBSERVED"),
            ([first, second, _reply("ollama", content=_RESULT, finish="")], "STOP_NOT_OBSERVED"),
            ([first, second, _reply("ollama", content=_RESULT, path=_NEXT_FILE)], "STOP_NOT_OBSERVED"),
        ):
            with self.subTest(error_code=error_code, final_reply=replies[-1]):
                accepted, requests, output = self._invoke(lambda: probe.probe_local(cfg), replies)
                self.assertFalse(accepted, output)
                self.assertIn(f"CapabilityProbeError: {error_code}", output)
                self.assertEqual(len(requests), len(replies))
                self.assertTrue(all(payload["think"] is False for _, payload, _ in requests))

    def test_cloud_rejects_successful_http_without_observable_thinking(self):
        cfg = EndpointConfig("openai_compat", "https://example.invalid/v1", _CLOUD_MODEL, think=True)
        basic = _reply("openai_compat", content="391")
        first = _reply("openai_compat", path=_MANIFEST, finish="tool_calls")
        final = _reply("openai_compat", content=_RESULT)
        accepted, requests, output = self._invoke(lambda: probe.probe_cloud(cfg), [basic, first, final])
        self.assertFalse(accepted, output)
        self.assertIn("CapabilityProbeError: THINKING_NOT_OBSERVED", output)
        self.assertEqual(len(requests), 1)

    def test_cloud_rejects_native_call_metadata_that_normalization_could_repair(self):
        cfg = EndpointConfig("openai_compat", "https://example.invalid/v1", _CLOUD_MODEL, think=True)
        basic = _reply("openai_compat", content="391", thinking="synthetic arithmetic reasoning")
        for field in ("id", "type", "arguments"):
            with self.subTest(field=field):
                first = _reply("openai_compat", path=_MANIFEST, finish="tool_calls")
                call = first["choices"][0]["message"]["tool_calls"][0]
                if field == "arguments":
                    call["function"]["arguments"] = {"path": _MANIFEST}
                else:
                    del call[field]
                accepted, requests, output = self._invoke(lambda: probe.probe_cloud(cfg), [basic, first])
                self.assertFalse(accepted, output)
                self.assertIn("CapabilityProbeError: NATIVE_CALL_INVALID", output)
                self.assertEqual(len(requests), 2)

    def test_local_only_rejects_conflicting_options_before_loading_config(self):
        for args in (["--cloud-only"], ["--live-e2e"], ["--model", "wrong-option"]):
            with (
                self.subTest(args=args),
                patch("sys.argv", ["probe", "--local-only", *args]),
                patch.object(probe, "load_dotenv") as dotenv,
                patch.object(probe, "create_client") as client,
                redirect_stderr(StringIO()),
                self.assertRaises(SystemExit) as caught,
            ):
                probe.main()
            self.assertEqual(caught.exception.code, 2)
            dotenv.assert_not_called()
            client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
