"""Issue #11 final-payload guard regressions, entirely scripted transports."""
import json
import math
import unittest
from unittest.mock import patch

from hivo.providers import create_client, groq_orchestrator, ollama_worker, RawHttpResponse, ProviderError
from hivo.providers import types


MESSAGES = [{"role": "system", "content": "Rules"}, {"role": "user", "content": "Task"}]
TOOLS = [{"type": "function", "function": {"name": "read", "description": "x" * 4000,
          "parameters": {"type": "object", "properties": {}}}}]


class ProviderBudgetTests(unittest.TestCase):
    def test_measurement_is_pure_and_matches_final_payload_including_tools(self):
        for config in [groq_orchestrator(), ollama_worker()]:
            calls = []
            client = create_client(config, api_key="test-key", transport=lambda *a: calls.append(a))
            with patch("hivo.providers.clients.resolve_api_key", side_effect=AssertionError("No credentials needed")):
                measured = client.measure_request(MESSAGES, tools=TOOLS)
            payload = client._build_payload(MESSAGES, tools=TOOLS)
            body = json.dumps(payload, ensure_ascii=False)
            self.assertEqual(measured.serialized_chars, len(body))
            self.assertEqual(measured.utf8_bytes, len(body.encode("utf-8")))
            self.assertGreater(measured.serialized_chars, measured.message_chars + 4000)
            self.assertFalse(calls)

    def test_request_guard_refuses_large_tools_before_transport(self):
        for config in [groq_orchestrator(), ollama_worker()]:
            calls = []
            client = create_client(config, api_key="test-key", transport=lambda *a: calls.append(a))
            with self.assertRaisesRegex(ProviderError, "budget"):
                client.chat(MESSAGES, tools=TOOLS,
                            request_budget=types.RequestBudget(max_serialized_chars=1000))
            self.assertFalse(calls)

    def test_estimate_is_explicitly_approximate_and_unicode_bytes_are_counted(self):
        client = create_client(ollama_worker(), transport=lambda *a: self.fail("No network"))
        budget = types.RequestBudget(max_estimated_input_tokens=1, bytes_per_token=3.0, safety_margin=0.2)
        size = client.measure_request([dict(MESSAGES[0], content="\u0645" * 30), MESSAGES[1]], request_budget=budget)
        self.assertGreater(size.utf8_bytes, size.serialized_chars)
        self.assertEqual(size.estimated_input_tokens, math.ceil(size.utf8_bytes / 3.0 * 1.2))
        self.assertFalse(size.tokens_exact)
        with self.assertRaises(ProviderError):
            client.chat(MESSAGES, request_budget=budget)

    def test_invalid_budget_settings_are_rejected(self):
        for args in [{"max_serialized_chars": 0}, {"max_estimated_input_tokens": -1},
                     {"bytes_per_token": 0}, {"bytes_per_token": float("nan")},
                     {"safety_margin": -0.1}]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                types.RequestBudget(**args)

    def test_413_is_not_retried_unchanged(self):
        calls = []
        def transport(*args):
            calls.append(args)
            return RawHttpResponse(413, '{"error":"too large"}', {})
        client = create_client(groq_orchestrator(), api_key="test-key", transport=transport)
        with self.assertRaises(ProviderError) as caught:
            client.chat(MESSAGES)
        self.assertEqual(caught.exception.status_code, 413)
        self.assertEqual(len(calls), 1)

    def test_extra_body_overrides_and_json_escaping_are_measured(self):
        from dataclasses import replace
        config = replace(groq_orchestrator(), extra_body=(("metadata", {"nested": "x" * 5000}),))
        client = create_client(config, api_key="fake", transport=lambda *a: self.fail("No transport"))
        messages = MESSAGES + [{"role": "assistant", "content": "", "tool_calls": [{
            "id": "a", "function": {"name": "read", "arguments": {"quoted": '\"' * 40}}}]}]
        measured = client.measure_request(messages)
        self.assertEqual(measured.utf8_bytes, len(json.dumps(client._build_payload(messages), ensure_ascii=False).encode("utf-8")))
        with self.assertRaises(ProviderError):
            client.chat(messages, request_budget=types.RequestBudget(max_serialized_chars=500))


if __name__ == "__main__":
    unittest.main()
