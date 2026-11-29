"""Offline route checks with loopback HTTP servers and scripted cloud replies."""

from contextlib import contextmanager, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
import json
from pathlib import Path
from threading import Thread
import unittest
from unittest.mock import patch
import urllib.request

from hivo.benchmarks import preflight
from hivo.providers import EndpointConfig, ProviderError, RawHttpResponse, create_client
from scripts import probe_hybrid_models as probe


_WORKER = "fixture-worker:2b"
_DIGEST = "a" * 64
_PULLED = {"model": _WORKER, "digest": _DIGEST, "details": {"quantization_level": "Q4_K_M"}}
_LOADED = {**_PULLED, "context_length": 4096, "size": 1024, "size_vram": 1024}
_CHAT = {"model": _WORKER, "done": True, "message": {"role": "assistant", "content": "ready"}}
_PROXY_REFUSAL = (407, {"Proxy-Authenticate": 'Basic realm="offline-fixture"'}, {})
_CLOUD_MODEL = "fixture-vendor/cloud-model:pinned"
_CLOUD_ENDPOINT = "https://cloud.example.invalid/v1"


@contextmanager
def _http_fixture(replies, *, default=(404, {}, {})):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def _reply(self):
            requests.append((self.command, self.path, self.headers.get("Proxy-Authorization")))
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            status, headers, body = replies.get(self.path, default)
            data = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        do_GET = _reply
        do_POST = _reply

        def log_message(self, *_):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            thread.join()


def _proxy_environment(url):
    return patch.dict("os.environ", {"http_proxy": url, "no_proxy": ""}, clear=True)


class OllamaRouteIdentityTests(unittest.TestCase):
    @staticmethod
    def _preflight(base_url):
        return preflight.run_preflight(
            repo_root=Path(__file__).resolve().parent,
            provider="local",
            worker_model=_WORKER,
            ollama_base_url=base_url,
            require_docker=False,
            min_free_gb=0,
            env={},
            cmd_runner=lambda *_: (1, "", "offline fixture"),
            disk_usage=lambda _: (1024, 0, 1024),
            which_fn=lambda _: None,
        )

    @staticmethod
    def _chat(base_url):
        config = EndpointConfig("ollama", base_url, _WORKER, num_ctx=4096, timeout_sec=2, max_retries=0)
        return create_client(config).chat([{"role": "user", "content": "Controlled fixture input."}])

    def test_metadata_and_chat_use_the_same_direct_loopback_route(self):
        routes = {
            "/fixture/api/tags": (200, {}, {"models": [_PULLED]}),
            "/fixture/api/ps": (200, {}, {"models": [_LOADED]}),
            "/fixture/api/chat": (200, {}, _CHAT),
        }
        with (
            _http_fixture(routes) as (origin, direct_requests),
            _http_fixture({}, default=_PROXY_REFUSAL) as (proxy, proxy_requests),
            _proxy_environment(proxy),
        ):
            base_url = f"{origin}/fixture"
            self.assertEqual(self._chat(base_url).reported_model, _WORKER)
            report = self._preflight(base_url)

        self.assertTrue(report["ready"], report)
        self.assertEqual(report["local_worker"]["loaded_digest"], _DIGEST)
        self.assertEqual(report["local_worker"]["base_url"], base_url)
        self.assertEqual(direct_requests, [
            ("POST", "/fixture/api/chat", None),
            ("GET", "/fixture/api/tags", None),
            ("GET", "/fixture/api/ps", None),
        ])
        self.assertEqual(proxy_requests, [])

    def test_loopback_redirect_is_not_evidence_for_either_adapter(self):
        routes = {
            "/api/tags": (200, {}, {"models": [_PULLED]}),
            "/api/ps": (302, {"Location": "/other-runners"}, {}),
            "/other-runners": (200, {}, {"models": [_LOADED]}),
            "/api/chat": (302, {"Location": "/other-chat"}, {}),
            "/other-chat": (200, {}, _CHAT),
        }
        with _http_fixture(routes) as (origin, requests):
            report = self._preflight(origin)
            with self.assertRaises(ProviderError) as caught:
                self._chat(origin)

        self.assertFalse(report["ready"])
        self.assertEqual(report["local_worker"]["status"], "unverifiable")
        self.assertTrue(report["local_worker"]["pulled"])
        self.assertIsNone(report["local_worker"]["loaded"])
        self.assertEqual(caught.exception.status_code, 302)
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(requests, [("GET", "/api/tags", None), ("GET", "/api/ps", None), ("POST", "/api/chat", None)])

    def test_hostname_keeps_proxy_semantics_and_reports_auth_failure(self):
        with (
            _http_fixture({}, default=_PROXY_REFUSAL) as (proxy, requests),
            _proxy_environment(proxy),
            patch.object(urllib.request, "_opener", None),
        ):
            # A hostname is not a literal loopback address, even when it resolves locally.
            base_url = proxy.replace("127.0.0.1", "localhost")
            report = self._preflight(base_url)
            with self.assertRaises(ProviderError) as caught:
                self._chat(base_url)

        self.assertFalse(report["ready"])
        self.assertEqual(report["failed_required"], ["local_worker_ollama"])
        self.assertEqual(report["local_worker"]["status"], "unverifiable")
        self.assertEqual(caught.exception.status_code, 407)
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(requests, [
            ("GET", f"{base_url}/api/tags", None),
            ("POST", f"{base_url}/api/chat", None),
        ])


class CloudRouteIdentityTests(unittest.TestCase):
    @staticmethod
    def _replies():
        def reply(message, finish):
            return {
                "model": _CLOUD_MODEL,
                "choices": [{"message": {"role": "assistant", **message}, "finish_reason": finish}],
            }

        def read(path, call_id):
            return reply({"tool_calls": [{
                "id": call_id,
                "type": "function",
                "function": {"name": "read_file", "arguments": json.dumps({"path": path})},
            }]}, "tool_calls")

        return [
            reply({"content": "391", "reasoning_content": "fixture arithmetic"}, "stop"),
            read("probe_manifest.txt", "manifest"),
            read("answer-a1b2c3d4.txt", "answer"),
            reply({"content": '{"receipt":"probe-1234abcd"}'}, "stop"),
        ]

    def _invoke(self, replies):
        cfg = EndpointConfig("openai_compat", _CLOUD_ENDPOINT, _CLOUD_MODEL, think=True)
        scripted = iter(replies)
        requests = []

        def transport(url, payload, headers, timeout):
            self.assertEqual(url, f"{_CLOUD_ENDPOINT}/chat/completions")
            self.assertNotIn("Authorization", headers)
            requests.append(payload["model"])
            return RawHttpResponse(200, json.dumps(next(scripted)), {})

        stdout = StringIO()
        with (
            patch.object(probe, "create_client", side_effect=lambda config: create_client(
                config, api_key="", transport=transport,
            )),
            patch.object(probe.secrets, "token_hex", side_effect=["a1b2c3d4", "1234abcd"]),
            redirect_stdout(stdout),
        ):
            result = probe.probe_cloud(cfg)
        return result, requests, stdout.getvalue()

    def test_exact_qualified_model_passes_but_unreported_or_fallback_model_stops_replay(self):
        ok, requests, output = self._invoke(self._replies())
        self.assertTrue(ok, output)
        self.assertEqual(requests, [_CLOUD_MODEL] * 4)

        stages = ("basic chat", "manifest read", "follow-up read", "terminal response")
        for index, stage in enumerate(stages):
            for reported in (None, "other-vendor/cloud-model:pinned", f"models/{_CLOUD_MODEL}"):
                with self.subTest(stage=stage, reported=reported):
                    replies = self._replies()
                    if reported is None:
                        del replies[index]["model"]
                    else:
                        replies[index]["model"] = reported
                    ok, requests, output = self._invoke(replies)
                    self.assertFalse(ok, output)
                    self.assertIn(f"CapabilityProbeError: MODEL_MISMATCH: {stage}", output)
                    self.assertEqual(requests, [_CLOUD_MODEL] * (index + 1))


if __name__ == "__main__":
    unittest.main()
