"""Controlled worker qualification and dev pairing; no provider inference."""

from dataclasses import replace
from pathlib import Path
import unittest
from unittest.mock import Mock, call

from hivo.benchmarks.preflight import run_preflight
from hivo.benchmarks.worker_qualification import (
    DevMeasurement,
    DevWorkerConfig,
    aggregate_paired_dev,
    compare_artifact_bytes,
    qualify_worker,
    worker_availability_matrix,
)


MODEL = "fixture-worker:3b-q4"
DIGEST = "a" * 64
QUANT = "Q4_K_M"
ENDPOINT = "http://127.0.0.1:11434"
GIB = 1024**3
PULLED = {"model": MODEL, "digest": DIGEST, "details": {"quantization_level": QUANT}}


def _preflight(*, model=MODEL, context=4096, loaded=None, free_gib=10):
    runner = {**PULLED, "context_length": context, "size": 2 * GIB, "size_vram": 2 * GIB}
    responses = {
        f"{ENDPOINT}/api/tags": {"models": [PULLED]},
        f"{ENDPOINT}/api/ps": {"models": [{**runner, **(loaded or {})}]},
    }
    http_get = Mock(side_effect=lambda url, _: responses[url])
    report = run_preflight(
        repo_root=Path.cwd(), provider="local", worker_model=model, worker_digest=DIGEST,
        worker_context=context, ollama_base_url=ENDPOINT, env={}, http_get=http_get,
        require_docker=False, cmd_runner=lambda *_: (1, "", ""), which_fn=lambda _: None,
        disk_usage=lambda _: (20 * GIB, (20 - free_gib) * GIB, free_gib * GIB),
    )
    return report, http_get


def _qualified(context=4096, *, replay="passed", artifact="passed", **kwargs):
    return qualify_worker(
        _preflight(context=context, **kwargs)[0],
        dependent_replay=replay, output_artifact=artifact, think=False, gpu_total_mib=6144,
    )


def _config(context=4096):
    return DevWorkerConfig(
        harness_sha="b" * 40, source_sha256="c" * 64, protocol_sha256="d" * 64,
        host_id="dev-host", model=MODEL, model_digest=DIGEST, quantization=QUANT,
        context=context, think=False, slice_role="dev",
    )


class WorkerQualificationTests(unittest.TestCase):
    def test_missing_exact_request_is_a_matrix_row_not_an_installed_substitute(self):
        absent = "fixture-worker:2b-q4"
        report, get = _preflight(model=absent)
        ready, _ = _preflight()
        available, missing = worker_availability_matrix([ready, report])
        get.assert_called_once_with(f"{ENDPOINT}/api/tags", 5.0)
        self.assertEqual((available["model"], available["loaded_digest"], available["gpu_residency_pct"]),
                         (MODEL, DIGEST, 100.0))
        self.assertEqual(missing, {
            "requested_model": absent, "model": absent, "status": "absent", "ready": False,
            "pulled": False, "loaded": None, "requested_digest": DIGEST, "pulled_digest": None,
            "loaded_digest": None, "requested_context": 4096, "loaded_context": None,
            "quantization_level": None, "gpu_residency_pct": None,
            "failed_required": ["local_worker_ollama"],
        })
        result = qualify_worker(report, think=False)
        self.assertEqual(result["status"], "host_missing_model")
        self.assertEqual(result["checks"], {"dependent_replay": "not_run", "output_artifact": "not_run"})
        self.assertEqual(result["availability"], missing)

    def test_cpu_spill_wrong_identity_and_other_host_gates_preempt_capabilities(self):
        for loaded, free, host, outcome in (
            ({"size_vram": 2 * GIB - 1}, 10, "cpu_spill", "host_cpu_spill"),
            ({"digest": "e" * 64}, 10, "digest_mismatch", "host_blocked"),
            ({"context_length": 2048}, 10, "context_mismatch", "host_blocked"),
            ({"details": {"quantization_level": "Q8_0"}}, 10, "quant_mismatch", "host_blocked"),
            ({}, 1, "ready", "host_blocked"),
        ):
            with self.subTest(host=host):
                report, get = _preflight(loaded=loaded, free_gib=free)
                qualified = qualify_worker(
                    report, dependent_replay="passed", output_artifact="passed", gpu_total_mib=4096,
                )
                self.assertEqual(qualified["availability"]["status"], host)
                self.assertIs(qualified["availability"]["ready"], False)
                self.assertEqual(qualified["status"], outcome)
                self.assertEqual(qualified["four_gib_status"], outcome)
                self.assertEqual(get.call_args_list, [
                    call(f"{ENDPOINT}/api/tags", 5.0), call(f"{ENDPOINT}/api/ps", 5.0),
                ])
                if host == "cpu_spill":
                    self.assertLess(qualified["availability"]["gpu_residency_pct"], 100)

    def test_exact_artifact_and_replay_outcomes_keep_fixture_failures_distinct(self):
        expected = b"\xef\xbb\xbfanswer\r\n"
        for replay, actual, oracle, check, status in (
            ("passed", expected, expected, "passed", "verified"),
            ("failed", expected, expected, "passed", "dependent_replay_failure"),
            ("passed", b"\xef\xbb\xbfanswer\n", expected, "failed", "output_artifact_failure"),
            ("passed", None, b"", "failed", "output_artifact_failure"),
            ("passed", b"", b"", "passed", "verified"),
            ("failed", expected, None, "fixture_error", "fixture_failure"),
            ("host_error", expected, expected, "passed", "host_probe_error"),
            ("not_run", expected, expected, "passed", "not_measured"),
        ):
            with self.subTest(status=status):
                artifact = compare_artifact_bytes(expected=oracle, observed=actual)
                result = _qualified(replay=replay, artifact=artifact)
                self.assertEqual(result["checks"], {"dependent_replay": replay, "output_artifact": check})
                self.assertEqual(result["status"], status)
                self.assertEqual(result["four_gib_status"], "not_measured")

    def test_four_gib_success_requires_capacity_measurement_on_the_passing_run(self):
        report, _ = _preflight()
        for capacity, status in ((None, "not_measured"), (6144, "not_measured"), (4096, "verified")):
            result = qualify_worker(
                report, dependent_replay="passed", output_artifact="passed", gpu_total_mib=capacity,
            )
            self.assertEqual((result["status"], result["four_gib_status"]), ("verified", status))
        with self.assertRaisesRegex(ValueError, "gpu_total_mib"):
            qualify_worker(report, gpu_total_mib=True)

    def test_opt_in_paired_dev_preserves_blocks_and_pairs_exact_measurements(self):
        control, variant = _config(), _config(2048)
        left = {
            "b": DevMeasurement(_qualified(), 30, 8),
            "a": DevMeasurement(_qualified(), 20, 7),
            "c": DevMeasurement(_qualified(loaded={"size_vram": 0})),
        }
        right = {
            "c": DevMeasurement(_qualified(2048), 11, 6),
            "a": DevMeasurement({**_qualified(2048), "four_gib_status": "verified"}, 13, 5),
            "b": DevMeasurement(_qualified(2048, replay="failed"), 10, 4),
        }
        self.assertIsNone(aggregate_paired_dev(control, variant, left, right, vary="context"))
        results = aggregate_paired_dev(control, variant, left, right, vary="context", enabled=True)
        self.assertEqual(results["meta"]["control"]["harness_sha"], "b" * 40)
        self.assertEqual(results["meta"]["variant"]["source_sha256"], "c" * 64)
        self.assertEqual(results["meta"]["variant"]["model_digest"], DIGEST)
        self.assertEqual((results["meta"]["variant"]["context"], results["meta"]["variant"]["think"]),
                         (2048, False))
        self.assertEqual(results["summary"], {
            "paired_n": 3, "comparable_n": 2, "control_verified_n": 2, "variant_verified_n": 2,
            "control_only_verified_n": 1, "variant_only_verified_n": 0, "jointly_verified_n": 1,
            "elapsed_delta_n": 1, "mean_elapsed_delta_ms": -7.0,
            "token_delta_n": 1, "mean_output_tokens_delta": -2,
        })
        a, b, c = results["cases"]
        self.assertEqual((a["case_id"], a["elapsed_delta_ms"], a["output_tokens_delta"]), ("a", -7, -2))
        self.assertEqual(a["variant"]["four_gib_status"], "not_measured")
        self.assertEqual((b["case_id"], b["variant"]["status"], b["elapsed_delta_ms"]),
                         ("b", "dependent_replay_failure", None))
        self.assertEqual((c["case_id"], c["control"]["status"], c["comparable"]), ("c", "host_cpu_spill", False))

    def test_paired_dev_refuses_unmatched_provenance_cases_and_measurements(self):
        control, variant = _config(), _config(2048)
        left = {"a": DevMeasurement(_qualified(), 20, 7)}
        right = {"a": DevMeasurement(_qualified(2048), 13, 5)}
        for bad_cfg, bad_cases, error in (
            (replace(variant, harness_sha="b" * 7), right, "harness_sha"),
            (replace(variant, think=True), right, "exactly one"),
            (replace(variant, protocol_sha256="e" * 64), right, "protocol"),
            (replace(variant, host_id="another-host"), right, "host"),
            (replace(variant, slice_role="held-out"), right, "dev"),
            (variant, {}, "case IDs"),
            (variant, left, "requested_context"),
            (replace(variant, model_digest="e" * 64), right, "exactly one"),
            (
                variant,
                {"a": replace(right["a"], qualification={**_qualified(2048), "gpu_total_mib": 4096})},
                "GPU capacity",
            ),
            (variant, {"a": replace(right["a"], elapsed_ms=float("nan"))}, "elapsed_ms"),
            (variant, {"a": replace(right["a"], output_tokens=True)}, "output_tokens"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                aggregate_paired_dev(control, bad_cfg, left, bad_cases, vary="context", enabled=True)
