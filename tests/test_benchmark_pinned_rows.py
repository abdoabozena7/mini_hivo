"""Offline frozen-input tests with real local dataset and manifest bytes."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
import io
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from hivo.benchmarks.manifest import load_benchmark_manifest
from hivo.benchmarks.pinned_rows import load_pinned_rows
from hivo.benchmarks.preflight import run_preflight
from scripts import run_swebench_hybrid as runner


_DEV, _FIRST, _SECOND = ("example__project-1", "example__project-3", "example__project-2")
_COMMITS = {_DEV: "1" * 40, _FIRST: "2" * 40, _SECOND: "3" * 40}
_IMAGES = {
    iid: f"registry.example.invalid/evals/{iid}@sha256:{str(index) * 64}"
    for index, iid in enumerate(_COMMITS, start=4)
}
_HARNESS_SHA = "7" * 40
_BUDGETS = {"max_orch_turns": 2, "max_worker_turns": 0, "max_elapsed_sec": 3.5}
_PROVENANCE = {"harness_sha": _HARNESS_SHA, "tool_profile_hash": "8" * 64, "seed": 23}
_F2P = "tests/test_values.py::test_increment"
_P2P = "tests/test_values.py::test_identity"
_TEST_PATCH = (
    "diff --git a/tests/test_values.py b/tests/test_values.py\n"
    "--- a/tests/test_values.py\n"
    "+++ b/tests/test_values.py\n"
    "@@ -1 +1 @@\n-assert increment(1) == 1\n+assert increment(1) == 2\n"
)


def _row(iid):
    return {
        "instance_id": iid,
        "base_commit": _COMMITS[iid],
        "repo": "example/project",
        "problem_statement": "Keep the café counter consistent.",
        "FAIL_TO_PASS": [_F2P],
        "PASS_TO_PASS": json.dumps([_P2P]),
        "test_patch": _TEST_PATCH,
    }


def _process(code=0, stdout=b""):
    return subprocess.CompletedProcess([], code, stdout, b"")


def _image_metadata(image, platform="linux/amd64"):
    return f"{platform} {json.dumps([image])}\n".encode()


class BenchmarkPinnedRowsTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(dir=runner.REPO_ROOT)
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.dataset_file = self.root / "rows.json"
        self.manifest_file = self.root / "manifest.json"
        self.rows = [_row(_SECOND), _row(_DEV), _row(_FIRST)]
        self.data = json.dumps(self.rows, ensure_ascii=False, indent=2).replace("\n", "\r\n").encode("utf-8")
        self._write_fixture(self.data)

    def _write_fixture(self, data, *, dataset_revision=None, images=None):
        self.dataset_file.write_bytes(data)
        manifest = {
            "schema_version": 1,
            "dataset": "example/benign-synthetic",
            "dataset_revision": dataset_revision or f"sha256:{sha256(data).hexdigest()}",
            "images": images if images is not None else _IMAGES,
            "cases": {iid: {"image": iid, "revision": commit} for iid, commit in _COMMITS.items()},
            "splits": {"dev": [_DEV], "held-out": [_FIRST, _SECOND], "release": []},
            "budgets": _BUDGETS,
            "provenance": _PROVENANCE,
        }
        self.manifest_file.write_bytes(json.dumps(manifest).encode("utf-8"))

    def _args(self, flag="--manifest"):
        return [flag, str(self.manifest_file), "--dataset-file", str(self.dataset_file)]

    def _local_preflight(self, **kwargs):
        def local_docker(args, _timeout):
            if args[1] == "info":
                return 0, "test-docker", ""
            self.assertEqual(args[1:3], ["network", "ls"])
            return 0, "none", ""

        return run_preflight(
            **{**kwargs, "repo_root": self.root},
            env=self.credentials,
            cmd_runner=local_docker,
            http_get=mock.Mock(side_effect=AssertionError("unexpected worker endpoint request")),
            disk_usage=lambda _path: (20 << 30, 0, 20 << 30),
            which_fn=lambda _exe: None,
        )

    def test_check_pins_bytes_and_rejects_equivalent_but_changed_json(self):
        manifest = load_benchmark_manifest(self.manifest_file)
        rows = load_pinned_rows(self.dataset_file, manifest=manifest, role="held-out")
        self.assertEqual(rows, (_row(_FIRST), _row(_SECOND)))
        with (
            mock.patch.object(runner, "_run_cmd") as shell,
            mock.patch.object(runner, "load_dotenv") as dotenv,
            mock.patch.object(runner, "run_preflight") as preflight,
            mock.patch.object(runner, "fetch_swebench_instances") as fetch,
            mock.patch.object(runner, "run_single_instance") as solve,
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(runner.main(self._args("--check-manifest")), 0)
            self.assertIn(f"sha256:{sha256(self.data).hexdigest()} role=held-out selected=2", stdout.getvalue())
            self.assertNotIn(_FIRST, stdout.getvalue())
            self.assertNotIn(_TEST_PATCH, stdout.getvalue())

            changed = self.data.replace(b"\r\n", b"\n")
            self.assertEqual(json.loads(self.data), json.loads(changed))
            self.dataset_file.write_bytes(changed)
            with self.assertRaises(SystemExit) as exc:
                runner.main(self._args())
            self.assertEqual(exc.exception.code, 2)
            self.assertIn("SHA-256 does not match", stderr.getvalue())
            for action in (shell, dotenv, preflight, fetch, solve):
                action.assert_not_called()

    def test_rejects_ambiguous_missing_mutable_and_mismatched_frozen_rows(self):
        invalid_rows = (
            (self.rows[:-1], "missing selected case 1"),
            ([*self.rows, _row(_FIRST)], "duplicate instance_id"),
            ([*self.rows, {"instance_id": ""}], "nonempty printable instance_id"),
            ([*self.rows[:-1], {**_row(_FIRST), "base_commit": None}], "full lowercase Git base_commit"),
            ([*self.rows[:-1], {**_row(_FIRST), "base_commit": "main"}], "full lowercase Git base_commit"),
            ([*self.rows[:-1], {**_row(_FIRST), "base_commit": _COMMITS[_SECOND]}], "does not match"),
        )
        for rows, reason in invalid_rows:
            with self.subTest(reason=reason):
                self._write_fixture(json.dumps(rows).encode())
                with self.assertRaisesRegex(ValueError, reason):
                    load_pinned_rows(self.dataset_file, manifest=load_benchmark_manifest(self.manifest_file), role="held-out")
        self._write_fixture(self.data.replace(b'"instance_id":', b'"instance_id": "shadow", "instance_id":', 1))
        with self.assertRaisesRegex(ValueError, "duplicate object key"):
            load_pinned_rows(
                self.dataset_file, manifest=load_benchmark_manifest(self.manifest_file), role="held-out",
            )
        self._write_fixture(self.data, dataset_revision="9" * 40)
        with self.assertRaisesRegex(ValueError, "exact dataset file bytes"):
            load_pinned_rows(
                self.dataset_file, manifest=load_benchmark_manifest(self.manifest_file), role="held-out",
            )

    def test_frozen_cli_rejects_overrides_and_mutable_image_before_preflight(self):
        with (
            mock.patch.object(runner, "run_preflight") as preflight,
            mock.patch.object(runner, "run_single_instance") as solve,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            for args in (
                [*self._args(), "--instances", _DEV],
                [*self._args(), "--slice-role", "release"],
                [*self._args(), "--skip-preflight"],
                [*self._args(), "--max-worker-turns", "1"],
            ):
                with self.subTest(arguments=args[-2:]), self.assertRaises(SystemExit) as exc:
                    runner.main(args)
                self.assertEqual(exc.exception.code, 2)
            self.assertIn("frozen manifest budget", stderr.getvalue())

            changed_rows = [*self.rows[:-1], {**_row(_FIRST), "base_commit": _COMMITS[_SECOND]}]
            self._write_fixture(json.dumps(changed_rows).encode())
            with self.assertRaises(SystemExit) as exc:
                runner.main(self._args())
            self.assertEqual(exc.exception.code, 2)
            self.assertIn("base_commit does not match", stderr.getvalue())

            self._write_fixture(self.data, images={**_IMAGES, _FIRST: "example/project:latest"})
            with self.assertRaises(SystemExit) as exc:
                runner.main(self._args())
            self.assertEqual(exc.exception.code, 2)
            self.assertIn("could not load a valid", stderr.getvalue())
        preflight.assert_not_called()
        solve.assert_not_called()

    def test_preflight_is_read_only_and_blocks_unavailable_images_and_credentials(self):
        self.credentials = {}
        output = self.root / "unused-output"

        def inspect(args, *, timeout):
            self.assertEqual(args[:3], ["docker", "image", "inspect"])
            image = args[-1]
            if image == _IMAGES[_FIRST]:
                return _process(stdout=_image_metadata(image, "linux/arm64"))
            self.assertEqual(image, _IMAGES[_SECOND])
            return _process(stdout=_image_metadata(_IMAGES[_DEV]))

        with (
            mock.patch.object(runner, "_git_head_sha", return_value=_HARNESS_SHA),
            mock.patch.object(runner, "_run_cmd", side_effect=inspect) as shell,
            mock.patch.object(runner, "run_preflight", side_effect=self._local_preflight),
            mock.patch.object(runner, "load_dotenv") as dotenv,
            mock.patch.object(runner, "fetch_swebench_instances") as fetch,
            mock.patch.object(runner, "run_single_instance") as solve,
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(runner.main([*self._args(), "--preflight-only", "--output-dir", str(output)]), 1)
            self.assertEqual([call.args[0][-1] for call in shell.call_args_list], [_IMAGES[_FIRST], _IMAGES[_SECOND]])
            self.assertIn("2/2 required linux/amd64 digest refs unavailable locally", stdout.getvalue())
            self.assertIn("provider_credentials", stdout.getvalue())
            self.assertIn("GROQ_API_KEY` is unset or empty", stdout.getvalue())
            self.assertIn("[BLOCKED]", stderr.getvalue())
            self.assertFalse(output.exists())
            for action in (dotenv, fetch, solve):
                action.assert_not_called()

    def test_replay_preserves_pins_and_budgets_without_pulls_or_solver(self):
        self.credentials = {"GROQ_API_KEY": "fixture-only-not-a-credential"}
        output = self.root / "run"
        inspections = []
        launched = []

        def docker(args, *, timeout, input_bytes=None):
            if args[:3] == ["docker", "image", "inspect"]:
                image = args[-1]
                inspections.append(image)
                if image == _IMAGES[_SECOND] and inspections.count(image) > 1:
                    return _process(1)
                return _process(stdout=_image_metadata(image))
            command = args[1]
            if command == "run":
                self.assertIn("--pull=never", args)
                self.assertIn("--platform=linux/amd64", args)
                self.assertEqual(args[args.index("--network") + 1], "none")
                self.assertIn(_IMAGES[_FIRST], args)
                launched.append(args)
                return _process(stdout=b"synthetic-container\n")
            if command == "exec":
                if "git apply" in args[-1]:
                    self.assertEqual(input_bytes, _TEST_PATCH.encode())
                    return _process()
                return _process(stdout=f"PASSED {_F2P}\nPASSED {_P2P}\n".encode())
            self.assertEqual(args, ["docker", "rm", "-f", "synthetic-container"])
            return _process()

        with (
            mock.patch.object(runner, "_git_head_sha", return_value=_HARNESS_SHA),
            mock.patch.object(runner, "_run_cmd", side_effect=docker),
            mock.patch.object(runner, "run_preflight", side_effect=self._local_preflight),
            mock.patch.object(runner, "load_dotenv"),
            mock.patch.object(runner, "fetch_swebench_instances") as fetch,
            mock.patch.object(runner, "run_single_instance", wraps=runner.run_single_instance) as execute,
            mock.patch.object(runner, "HybridAgentRunner") as solve,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(runner.main([*self._args(), "--output-dir", str(output)]), 2)
            self.assertIn("[BLOCKED]", stderr.getvalue())
            fetch.assert_not_called()
            solve.assert_not_called()
        self.assertEqual(inspections, [_IMAGES[iid] for iid in (_FIRST, _SECOND, _FIRST, _SECOND)])
        self.assertEqual(len(launched), 2)
        self.assertEqual([call.args[0]["instance_id"] for call in execute.call_args_list], [_FIRST, _SECOND])
        for call, iid in zip(execute.call_args_list, (_FIRST, _SECOND), strict=True):
            self.assertEqual(call.kwargs["image_ref"], _IMAGES[iid])
            self.assertEqual({field: call.kwargs[field] for field in _BUDGETS}, _BUDGETS)
        payload = json.loads((output / "results.json").read_bytes())
        meta = payload["meta"]
        self.assertEqual(meta["manifest_sha256"], sha256(self.manifest_file.read_bytes()).hexdigest())
        self.assertEqual(meta["dataset_sha256"], sha256(self.dataset_file.read_bytes()).hexdigest())
        self.assertEqual(meta["benchmark_version"], f"sha256:{meta['dataset_sha256']}")
        self.assertEqual(meta["seed"], _PROVENANCE["seed"])
        self.assertEqual(meta["harness_sha"], _HARNESS_SHA)
        self.assertEqual(meta["manifest_provenance"], _PROVENANCE)
        self.assertEqual(meta["budgets"], _BUDGETS)
        self.assertEqual(meta["run_status"], "preflight_blocked")
        self.assertEqual(meta["planned_instance_ids"], [_FIRST, _SECOND])
        self.assertEqual(payload["summary"]["total_n"], 2)
        first, blocked = payload["cases"]
        self.assertEqual(first["status"], "INVALID_BASELINE")
        self.assertEqual(blocked["failure_boundary"], "pinned_image")
        self.assertFalse(blocked["solve_attempted"])
        self.assertEqual([(case["base_commit"], case["image"]) for case in (first, blocked)], [
            (_COMMITS[_FIRST], _IMAGES[_FIRST]), (_COMMITS[_SECOND], _IMAGES[_SECOND]),
        ])
