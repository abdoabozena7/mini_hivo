"""Offline tests for the benchmark's read-only Ollama qualification gate."""

from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from functools import partial
from io import BytesIO, StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, call, patch
from urllib.request import HTTPHandler
from urllib.response import addinfourl

from hivo.benchmarks import preflight


MODEL = "fixture-worker:2b-q4"
DIGEST = "a" * 64
OTHER_DIGEST = "b" * 64
ENDPOINT = "http://ollama.fixture.invalid:11434"
QUANT = "Q4_K_M"
GIB = 1024**3
PULLED = {"name": MODEL, "digest": DIGEST, "details": {"quantization_level": QUANT}}
LOADED = {
    **PULLED, "context_length": 4096, "size": 2 * GIB, "size_vram": 2 * GIB,
}


class BenchmarkLocalPreflightTests(unittest.TestCase):
    def run_probe(self, *, tags, runners, **kwargs):
        endpoint = kwargs.pop("expected_endpoint", ENDPOINT)
        responses = {
            f"{endpoint}/api/tags": {"models": tags},
            f"{endpoint}/api/ps": {"models": runners},
        }

        def fake_get(url, _timeout):
            return responses[url]

        http_get = kwargs.pop("http_get", Mock(side_effect=fake_get))
        report = preflight.run_preflight(
            repo_root=Path("__preflight_fixture__"),
            worker_model=kwargs.pop("worker_model", MODEL),
            provider=kwargs.pop("provider", "groq"),
            require_docker=False,
            env=kwargs.pop("env", {"GROQ_API_KEY": "fixture-only", "OLLAMA_BASE_URL": ENDPOINT}),
            cmd_runner=lambda *_: (1, "", "Docker not available in test"),
            http_get=http_get,
            disk_usage=lambda _: (20 * GIB, 10 * GIB, 10 * GIB),
            which_fn=lambda _: None,
            **kwargs,
        )
        return report, http_get

    def test_pulled_but_unloaded_is_not_ready(self):
        report, http_get = self.run_probe(tags=[PULLED], runners=[])
        self.assertFalse(report["ready"])
        self.assertEqual(report["failed_required"], ["local_worker_ollama"])
        self.assertIsNone(report["gpu_residency_pct"])
        self.assertEqual(report["local_worker"]["status"], "pulled_unloaded")
        self.assertTrue(report["local_worker"]["pulled"])
        self.assertFalse(report["local_worker"]["loaded"])
        worker_check = next(check for check in report["checks"] if check["name"] == "local_worker_ollama")
        self.assertIn("think: false", worker_check["hint"])
        self.assertEqual(http_get.call_args_list, [
            call(f"{ENDPOINT}/api/tags", 5.0), call(f"{ENDPOINT}/api/ps", 5.0),
        ])

    def test_absence_does_not_accept_another_tag_or_default_to_any_tag(self):
        for requested, other in [(MODEL, MODEL + "-suffix"), ("fixture-worker", MODEL)]:
            with self.subTest(model=requested):
                report, http_get = self.run_probe(
                    worker_model=requested, tags=[dict(PULLED, name=other)], runners=[LOADED],
                )
                self.assertFalse(report["ready"])
                self.assertEqual(report["local_worker"]["status"], "absent")
                self.assertIsNone(report["gpu_residency_pct"])
                http_get.assert_called_once_with(f"{ENDPOINT}/api/tags", 5.0)

        report, _ = self.run_probe(
            worker_model="registry.ollama.ai/library/fixture-worker",
            tags=[dict(PULLED, name="fixture-worker:latest")],
            runners=[dict(LOADED, name="fixture-worker:latest")],
        )
        self.assertTrue(report["ready"])
        self.assertEqual(report["local_worker"]["model"], "fixture-worker:latest")

    def test_local_cli_exact_worker_and_context_use_only_metadata_gets(self):
        requests = []

        def fake_open(request):
            requests.append((request.get_method(), request.full_url, request.data))
            models = {
                f"{ENDPOINT}/api/tags": [PULLED],
                f"{ENDPOINT}/api/ps": [dict(LOADED, context_length=2048)],
            }[request.full_url]
            response = addinfourl(
                BytesIO(json.dumps({"models": models}).encode()), {}, request.full_url, 200,
            )
            response.msg = "OK"
            return response

        run = partial(
            preflight.run_preflight,
            env={},
            cmd_runner=lambda *_: (1, "", "Docker not available in test"),
            disk_usage=lambda _: (20 * GIB, 10 * GIB, 10 * GIB),
            which_fn=lambda _: None,
        )
        argv = [
            "--provider", "local", "--worker-model", MODEL,
            "--worker-context", "2048", "--worker-digest", f"sha256:{DIGEST}",
            "--ollama-base-url", ENDPOINT, "--skip-docker", "--json",
        ]
        stdout, stderr = StringIO(), StringIO()
        with (
            patch.object(preflight, "run_preflight", side_effect=run),
            patch("urllib.request.getproxies", return_value={}),
            patch.object(HTTPHandler, "http_open", side_effect=fake_open),
            patch.object(Path, "open", side_effect=AssertionError("must not read any dotenv file")),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            self.assertEqual(preflight.main(argv), 0)
            with self.assertRaises(SystemExit) as invalid:
                preflight.main([*argv, "--skip-local-worker"])
            self.assertEqual(invalid.exception.code, 2)

        report = json.loads(stdout.getvalue())
        self.assertTrue(report["ready"])
        self.assertEqual(report["gpu_residency_pct"], 100.0)
        self.assertEqual(report["local_worker"]["loaded_digest"], DIGEST)
        self.assertEqual(report["local_worker"]["loaded_context"], 2048)
        self.assertEqual(report["local_worker"]["quantization_level"], QUANT)
        self.assertEqual(requests, [
            ("GET", f"{ENDPOINT}/api/tags", None), ("GET", f"{ENDPOINT}/api/ps", None),
        ])

    def test_exact_identity_and_context_gate_residency_attribution(self):
        cases = [
            ("loaded tag", dict(LOADED, name=MODEL + "-suffix"), {}, "pulled_unloaded"),
            ("conflicting names", dict(LOADED, model=MODEL + "-suffix"), {}, "unverifiable"),
            ("loaded digest", dict(LOADED, digest=OTHER_DIGEST), {}, "digest_mismatch"),
            ("requested digest", LOADED, {"worker_digest": OTHER_DIGEST}, "digest_mismatch"),
            ("quantization", {**LOADED, "details": {"quantization_level": "Q8_0"}}, {}, "quant_mismatch"),
            ("larger context", dict(LOADED, context_length=8192), {}, "context_mismatch"),
            ("missing context", dict(LOADED, context_length=None), {}, "unverifiable"),
            ("missing digest", dict(LOADED, digest=None), {}, "unverifiable"),
            ("missing quantization", dict(LOADED, details={}), {}, "unverifiable"),
            ("invalid VRAM", dict(LOADED, size_vram=3 * GIB), {}, "unverifiable"),
            ("malformed listing", None, {}, "unverifiable"),
        ]
        for label, runner, options, status in cases:
            with self.subTest(case=label):
                report, _ = self.run_probe(
                    tags=[PULLED], runners=None if runner is None else [runner], **options,
                )
                self.assertFalse(report["ready"])
                self.assertEqual(report["local_worker"]["status"], status)
                self.assertIsNone(report["gpu_residency_pct"])

    def test_near_full_vram_is_still_cpu_spill(self):
        for size_vram in (0, 2 * GIB - 1):
            with self.subTest(size_vram=size_vram):
                report, _ = self.run_probe(tags=[PULLED], runners=[dict(LOADED, size_vram=size_vram)])
                self.assertFalse(report["ready"])
                self.assertEqual(report["local_worker"]["status"], "cpu_spill")
                self.assertLess(report["gpu_residency_pct"], 100.0)

    def test_endpoint_precedence_is_explicit_env_dotenv_then_default(self):
        explicit = "https://explicit.fixture.invalid/prefix"
        dotenv = "http://dotenv.fixture.invalid:11434"
        cases = [
            (f" {explicit}/ ", ENDPOINT, dotenv, explicit, False),
            (None, ENDPOINT, dotenv, ENDPOINT, False),
            (None, "", dotenv, dotenv, True),
            (None, "", "", "http://127.0.0.1:11434", True),
        ]
        for override, process, config, selected, reads_file in cases:
            with self.subTest(endpoint=selected):
                with patch.object(
                    Path, "open",
                    return_value=StringIO(f'# fake config\nexport OLLAMA_BASE_URL="{config}"\n'),
                ) as read:
                    report, http_get = self.run_probe(
                        tags=[PULLED], runners=[LOADED],
                        expected_endpoint=selected, ollama_base_url=override,
                        env={"GROQ_API_KEY": "fixture-only", "OLLAMA_BASE_URL": process},
                    )

                self.assertTrue(report["ready"])
                self.assertEqual(report["local_worker"]["base_url"], selected)
                self.assertEqual(read.call_count, int(reads_file))
                self.assertEqual(http_get.call_args_list, [
                    call(f"{selected}/api/tags", 5.0), call(f"{selected}/api/ps", 5.0),
                ])

    def test_http_redirect_does_not_change_the_evidence_endpoint(self):
        requests = []

        def fake_open(request):
            requests.append(request.full_url)
            headers = Message()
            headers["Location"] = "http://other.fixture.invalid/api/tags"
            response = addinfourl(BytesIO(), headers, request.full_url, 302)
            response.msg = "Found"
            return response

        with (
            patch("urllib.request.getproxies", return_value={}),
            patch.object(HTTPHandler, "http_open", side_effect=fake_open),
        ):
            report, _ = self.run_probe(
                tags=[], runners=[], http_get=preflight._default_http_json_getter,
            )
        self.assertFalse(report["ready"])
        self.assertEqual(report["local_worker"]["status"], "unverifiable")
        self.assertEqual(requests, [f"{ENDPOINT}/api/tags"])

    def test_bad_explicit_configuration_does_not_probe_a_default(self):
        cases = [
            {"ollama_base_url": "http://fixture-redacted@ollama.fixture.invalid"},
            {"worker_context": 8193},
            {"worker_digest": DIGEST[:12]},
        ]
        for options in cases:
            with self.subTest(field=next(iter(options))):
                report, http_get = self.run_probe(tags=[PULLED], runners=[LOADED], **options)
                self.assertFalse(report["ready"])
                self.assertEqual(report["local_worker"]["status"], "unverifiable")
                self.assertIsNone(report["gpu_residency_pct"])
                self.assertNotIn("fixture-redacted", json.dumps(report))
                http_get.assert_not_called()

    def test_hybrid_orchestrator_only_does_not_probe_ollama(self):
        for key in ("fixture-only", ""):
            with self.subTest(has_credentials=bool(key)):
                with patch.object(Path, "open", return_value=StringIO(f"GROQ_API_KEY={key}\n")):
                    report, http_get = self.run_probe(
                        tags=[], runners=[], require_local_worker=False, env={},
                    )
                self.assertEqual(report["ready"], bool(key))
                self.assertIsNone(report["local_worker"])
                self.assertIsNone(report["gpu_residency_pct"])
                self.assertNotIn("fixture-only", json.dumps(report))
                http_get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
