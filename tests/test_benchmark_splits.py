"""Offline tests for frozen, version-pinned benchmark cohorts."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
import unittest

from hivo.benchmarks.manifest import load_benchmark_manifest


DEV = "example__project-10"
HELD_OUT = ("example__project-30", "example__project-20")
RELEASE = "example__project-40"
IMAGE = "registry.example.invalid:5000/evals/project@sha256:" + "a" * 64


def _manifest() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "dataset": "example/frozen-suite",
        "dataset_revision": "a" * 40,
        "images": {"project": IMAGE},
        "cases": {
            case_id: {"image": "project", "revision": "b" * 40}
            for case_id in (DEV, *HELD_OUT, RELEASE)
        },
        "splits": {"dev": [DEV], "held-out": list(HELD_OUT), "release": [RELEASE]},
        "budgets": {"max_orch_turns": 14, "max_worker_turns": 0, "max_elapsed_sec": 420},
        "provenance": {"harness_sha": "c" * 40, "tool_profile_hash": "d" * 64, "seed": 42},
    }


class BenchmarkSplitTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(__file__).resolve().parent.parent
        fixture_dir = TemporaryDirectory(dir=root)
        self.addCleanup(fixture_dir.cleanup)
        self.path = Path(fixture_dir.name) / "manifest.json"

    def _write(self, payload: dict[str, Any]) -> None:
        self.path.write_text(json.dumps(payload), encoding="utf-8")

    def test_exact_held_out_selection_is_independent_of_seed(self) -> None:
        payload = _manifest()
        self._write(payload)
        first = load_benchmark_manifest(self.path)
        self.assertEqual(first.ids_for("held-out"), HELD_OUT)
        self.assertEqual(first.ids_for("dev"), (DEV,))
        self.assertEqual(first.ids_for("release"), (RELEASE,))
        self.assertEqual(first.image_for(HELD_OUT[0]), IMAGE)
        self.assertEqual(first.cases[HELD_OUT[0]].revision, "b" * 40)
        self.assertEqual(first.budgets.max_worker_turns, 0)
        self.assertEqual(first.sha256, sha256(self.path.read_bytes()).hexdigest())
        self.assertEqual(load_benchmark_manifest(self.path).ids_for("held-out"), HELD_OUT)
        with self.assertRaises(TypeError):
            first.splits["held-out"] = (DEV,)
        with self.assertRaisesRegex(ValueError, "role"):
            first.ids_for("calibration")

        payload["provenance"]["seed"] = 1337
        self._write(payload)
        second = load_benchmark_manifest(self.path)
        self.assertEqual(second.ids_for("held-out"), HELD_OUT)
        self.assertNotEqual(second.sha256, first.sha256)

    def test_rejects_overlap_and_unknown_or_unassigned_cases(self) -> None:
        for role, extra_id, error in (
            ("held-out", DEV, "overlap"),
            ("release", HELD_OUT[0], "overlap"),
            ("dev", DEV, "duplicate"),
            ("dev", "not-declared", "unknown case"),
        ):
            with self.subTest(role=role, extra_id=extra_id):
                payload = _manifest()
                payload["splits"][role].append(extra_id)
                self._write(payload)
                with self.assertRaisesRegex(ValueError, error):
                    load_benchmark_manifest(self.path)

        payload = _manifest()
        payload["splits"]["release"].clear()
        self._write(payload)
        with self.assertRaisesRegex(ValueError, "unassigned"):
            load_benchmark_manifest(self.path)

    def test_rejects_mutable_or_missing_revisions(self) -> None:
        for owner, key in (("dataset", "dataset_revision"), ("case", "revision")):
            for revision in ("main", "3abcd7e", None):
                with self.subTest(owner=owner, revision=revision):
                    payload = _manifest()
                    target = payload if owner == "dataset" else payload["cases"][HELD_OUT[0]]
                    if revision is None:
                        del target[key]
                    else:
                        target[key] = revision
                    self._write(payload)
                    with self.assertRaisesRegex(ValueError, key):
                        load_benchmark_manifest(self.path)

    def test_rejects_mutable_images_and_undeclared_image_keys(self) -> None:
        for image_ref in ("evals/project:latest", "evals/project@sha256:abcd"):
            with self.subTest(image_ref=image_ref):
                payload = _manifest()
                payload["images"]["project"] = image_ref
                self._write(payload)
                with self.assertRaisesRegex(ValueError, "sha256"):
                    load_benchmark_manifest(self.path)

        payload = _manifest()
        payload["cases"][HELD_OUT[0]]["image"] = "undeclared"
        self._write(payload)
        with self.assertRaisesRegex(ValueError, "unknown image"):
            load_benchmark_manifest(self.path)

    def test_rejects_invalid_budgets_and_incomplete_provenance(self) -> None:
        for key, value in (
            ("max_orch_turns", True),
            ("max_worker_turns", -1),
            ("max_elapsed_sec", float("inf")),
        ):
            with self.subTest(key=key):
                payload = _manifest()
                payload["budgets"][key] = value
                self._write(payload)
                with self.assertRaisesRegex(ValueError, key):
                    load_benchmark_manifest(self.path)

        payload = _manifest()
        del payload["provenance"]["tool_profile_hash"]
        self._write(payload)
        with self.assertRaisesRegex(ValueError, "tool_profile_hash"):
            load_benchmark_manifest(self.path)

    def test_rejects_ambiguous_json_keys(self) -> None:
        raw = json.dumps(_manifest()).replace('"held-out":', '"held-out": [], "held-out":', 1)
        self.path.write_text(raw, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate.*held-out"):
            load_benchmark_manifest(self.path)
