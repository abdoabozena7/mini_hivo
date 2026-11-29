"""Offline tests of the SWE-bench runner's baseline and artifact boundaries."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
import io
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from scripts import run_swebench_hybrid as runner


_REPO = "example/project"
_INSTANCE = "example__project-1"
_F2P = "tests/test_behavior.py::test_fix"
_P2P = "tests/test_behavior.py::test_preserve"
_TEST_PATCH = (
    "diff --git a/tests/test_behavior.py b/tests/test_behavior.py\n"
    "--- a/tests/test_behavior.py\n"
    "+++ b/tests/test_behavior.py\n"
    "@@ -1 +1 @@\n-old\n+new\n"
)


def _process(code: int = 0, stdout: bytes = b"", stderr: bytes = b""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


def _case() -> dict:
    return {
        "instance_id": _INSTANCE,
        "repo": _REPO,
        "problem_statement": "Keep the return value consistent.",
        "FAIL_TO_PASS": [_F2P],
        "PASS_TO_PASS": [_P2P],
        "test_patch": _TEST_PATCH,
    }


class BenchmarkRunnerBoundaryTests(unittest.TestCase):
    def test_django_equivalent_labels_keep_full_identity(self):
        fixed = "test_item (catalog.test_index.IndexTests)"
        kept = "test_item (orders.test_index.IndexTests)"
        output = (
            "test_item (catalog.test_index.IndexTests.test_item)\n"
            "Exercises the selected item. ... ok\n"
            "test_item (auxiliary.test_index.IndexTests.test_item) ... ok\n"
        )
        result = runner._check_test_targets("django/django", output, [fixed], [kept])
        self.assertEqual(result["f2p_details"], {fixed: "PASSED"})
        self.assertEqual(result["p2p_failed"], {kept: "MISSING"})

        duplicates = output + "test_item (catalog.test_index.IndexTests) ... ok\n"
        result = runner._check_test_targets("django/django", duplicates, [fixed], [])
        self.assertFalse(result["f2p_all_passed"])
        self.assertEqual(result["f2p_details"], {fixed: "COLLISION"})

    def test_pytest_node_ids_keep_parameters_and_require_unique_targets(self):
        wanted = "tests/test_behavior.py::TestExamples::test_fix[one - two]"
        missing = "other/test_behavior.py::TestExamples::test_fix[one - two]"
        result = runner._check_test_targets(
            _REPO,
            "FAILED ./tests/test_behavior.py::TestExamples::test_fix[one - two] - AssertionError\n",
            [wanted],
            [missing],
        )
        self.assertEqual(result["f2p_details"], {wanted: "FAILED"})
        self.assertEqual(result["p2p_failed"], {missing: "MISSING"})

        result = runner._check_test_targets(
            _REPO, f"PASSED {wanted}\n", [wanted], [f"./{wanted}"],
        )
        self.assertFalse(result["f2p_all_passed"])
        self.assertFalse(result["p2p_all_passed"])

    def test_baseline_requires_applied_test_patch_and_real_failure_exit(self):
        output = f"FAILED {_F2P} - AssertionError\nPASSED {_P2P}\n"
        cases = [
            ("apply failed", False, 1, output),
            ("zero exit with failed test", True, 0, output),
            ("interrupted or collection error", True, 2, output),
            ("runner missing", True, 127, output),
            ("expected failure", True, 1, f"XFAIL {_F2P}\nPASSED {_P2P}\n"),
            ("skipped", True, 1, f"SKIPPED {_F2P}\nPASSED {_P2P}\n"),
        ]
        for label, applied, exit_code, test_output in cases:
            with (
                self.subTest(case=label),
                tempfile.TemporaryDirectory(dir=runner.REPO_ROOT) as td,
                mock.patch.object(runner, "_run_cmd", return_value=_process()),
                mock.patch.object(runner, "_docker_eval_once", return_value={
                    "infra_ok": True, "patch_applied": True, "test_patch_applied": applied,
                    "exit_code": exit_code, "output": test_output,
                }),
                mock.patch.object(runner, "_extract_testbed_to_host") as extract,
                mock.patch.object(runner, "HybridAgentRunner") as agent,
                redirect_stdout(io.StringIO()),
            ):
                extract.side_effect = AssertionError("invalid baseline entered workspace extraction")
                record = runner.run_single_instance(
                    _case(), run_dir=Path(td),
                    orch_cfg=SimpleNamespace(model="test-orch"),
                    worker_cfg=SimpleNamespace(model="test-worker"),
                    keep_images=True, max_orch_turns=3, max_worker_turns=2, max_elapsed_sec=30.0,
                )
                extract.assert_not_called()
                agent.assert_not_called()
                self.assertEqual(record["status"], "INVALID_BASELINE")
                self.assertIsNone(record["solve_elapsed_ms"])
                self.assertFalse(record["resolved"])

    def test_candidate_application_failure_does_not_run_tests(self):
        cases = [
            (b"source diff", [_process(1, stderr=b"does not apply")], False),
            (b"", [_process(1, stderr=b"does not apply")], True),
        ]
        for model_patch, apply_results, model_applied in cases:
            with (
                self.subTest(has_model_patch=bool(model_patch)),
                mock.patch.object(runner, "_run_cmd", side_effect=[
                    _process(stdout=b"evaluation-container\n"), *apply_results, _process(),
                ]) as shell,
            ):
                result = runner._docker_eval_once(
                    "test-image", repo=_REPO, eval_cmd="pytest", model_patch=model_patch,
                    test_patch=_TEST_PATCH.encode(),
                )
                self.assertEqual(result["patch_applied"], model_applied)
                self.assertFalse(result["test_patch_applied"])
                self.assertIsNone(result["exit_code"])
                self.assertEqual(shell.call_count, 3)
                self.assertEqual(shell.call_args_list[-1].args[0], ["docker", "rm", "-f", "evaluation-container"])

    def test_candidate_rejects_successful_target_lines_from_failed_runner(self):
        targets = runner._check_test_targets(_REPO, f"PASSED {_F2P}\nPASSED {_P2P}\n", [_F2P], [_P2P])
        self.assertFalse(runner._test_runner_errors({"exit_code": 0}, targets, baseline=False))
        for exit_code in (None, 1, 2, 5, 125):
            with self.subTest(exit=exit_code):
                self.assertTrue(runner._test_runner_errors({"exit_code": exit_code}, targets, baseline=False))
        failures = runner._check_test_targets(_REPO, f"FAILED {_F2P}\nPASSED {_P2P}\n", [_F2P], [_P2P])
        self.assertFalse(runner._test_runner_errors({"exit_code": 1}, failures, baseline=False))
        self.assertFalse(failures["f2p_all_passed"])

    def test_fresh_checks_grade_and_export_the_same_baseline_patch(self):
        missing, blocked = "example__project-2", "example__project-3"
        started = iter(("baseline", "first-check", "second-check", "grader"))
        active: set[str] = set()
        removed: list[str] = []
        applied: list[tuple[str, bytes]] = []
        pulls: list[str] = []
        expected = b"new \xff\r\n"

        def fake_docker(args, *, input_bytes=None, timeout):
            action = args[1]
            self.assertEqual(args[0], "docker")
            if action == "pull":
                pulls.append(args[2])
                if args[2] == runner._swebench_image_name(blocked):
                    raise subprocess.TimeoutExpired(args, timeout)
                return _process()
            if action == "run":
                self.assertIn("--rm", args)
                self.assertEqual(args[args.index("--network") + 1], "none")
                if "-d" not in args:
                    return _process()
                cid = next(started)
                self.assertFalse(active)
                active.add(cid)
                return _process(stdout=cid.encode())
            if action == "rm":
                self.assertEqual(args[2], "-f")
                active.remove(args[3])
                removed.append(args[3])
                return _process()
            self.assertEqual(action, "exec")
            cid, script = args[3], args[-1]
            self.assertIn(cid, active)
            if "git apply" in script:
                self.assertIsInstance(input_bytes, bytes)
                applied.append((cid, input_bytes))
                return _process()
            self.assertIn("exec pytest", script)
            if cid == "baseline":
                return _process(1, f"FAILED {_F2P} - AssertionError\nPASSED {_P2P}\n".encode())
            if cid == "first-check":
                raise subprocess.TimeoutExpired(args, timeout)
            if cid == "second-check":
                return _process(1, b"Only the second run output")
            self.assertEqual(cid, "grader")
            return _process(0, f"PASSED {_F2P}\nPASSED {_P2P}\n".encode())

        def fake_extraction(_image, repo_dir):
            repo_dir.mkdir()
            (repo_dir / "app.dat").write_bytes(b"old \xff\r\n")
            (repo_dir / ".gitignore").write_bytes(b"generated.out\n")
            return runner.strip_git_and_reinit(repo_dir)

        def fake_solve(prompt):
            self.assertNotIn(_F2P, prompt)
            self.assertNotIn(_TEST_PATCH, prompt)
            repo_dir, config = agent.call_args.args
            index = repo_dir / ".git" / "index"
            (repo_dir / "app.dat").write_bytes(expected)
            subprocess.run(["git", "add", "app.dat"], cwd=repo_dir, capture_output=True, check=True)
            original_index = index.read_bytes()
            (repo_dir / "added.py").write_bytes(b"added = True\n")
            (repo_dir / "generated.out").write_bytes(b"ignored result\n")
            test_tool, = config.extra_orchestrator_tools
            args = {"test_target": "tests/test_behavior.py"}
            first = test_tool.handler(args, None)
            self.assertFalse(first["ok"])
            self.assertIn("timed out", str(first))
            second = test_tool.handler(args, None)
            self.assertTrue(second["ok"])
            self.assertEqual(second["data"]["exit_code"], 1)
            self.assertEqual(second["data"]["output"], "Only the second run output")
            self.assertEqual(index.read_bytes(), original_index)

            usage = SimpleNamespace(prompt_tokens=5, cached_tokens=2, completion_tokens=1, reasoning_tokens=0)
            action = {"event": "orchestrator_tool", "tool": "run_repo_tests", "action_audit": config.action_auditor(
                "run_repo_tests", args, protected_paths=config.protected_paths,
            )}
            return SimpleNamespace(
                status="completed", error=None, orchestrator_turns=3, orchestrator_tool_calls=2,
                orchestrator_reasoning_chars=0, worker_runs=[], trace=[action, action.copy()],
                orchestrator_model=config.orchestrator.model, worker_model=config.worker.model,
                orchestrator_usage=usage, worker_usage=usage,
            )

        with (
            tempfile.TemporaryDirectory(dir=runner.REPO_ROOT) as td,
            mock.patch.object(runner, "load_dotenv"),
            mock.patch.object(runner, "_git_head_sha", return_value="offline-test"),
            mock.patch.object(runner, "fetch_swebench_instances", return_value=[
                _case(), {**_case(), "instance_id": blocked},
            ]),
            mock.patch.object(runner, "_run_cmd", side_effect=fake_docker),
            mock.patch.object(runner, "_extract_testbed_to_host", side_effect=fake_extraction),
            mock.patch.object(runner, "HybridAgentRunner") as agent,
            redirect_stdout(io.StringIO()),
        ):
            agent.return_value.run.side_effect = fake_solve
            run_dir = Path(td) / "run"
            rc = runner.main([
                "--skip-preflight", "--keep-images", "--output-dir", str(run_dir),
                "--instances", missing, blocked, _INSTANCE,
            ])
            self.assertEqual(rc, 1, "an incomplete cohort cannot succeed")
            payload = json.loads((run_dir / "results.json").read_bytes())
            self.assertEqual(payload["summary"]["total_n"], 3)
            self.assertFalse(payload["summary"]["cohort_complete"])
            self.assertEqual(payload["summary"]["solve_latency_sample_n"], 1)
            self.assertEqual(payload["summary"]["wall_latency_sample_n"], 2)
            self.assertEqual([r["instance_id"] for r in payload["cases"]], [missing, blocked, _INSTANCE])
            absent, failed, graded = payload["cases"]
            self.assertEqual(absent["status"], "not_run")
            self.assertIsNone(absent["wall_elapsed_ms"])
            self.assertEqual(failed["status"], "docker_pull_failed")
            self.assertIsNone(failed["solve_elapsed_ms"])
            self.assertGreaterEqual(graded["wall_elapsed_ms"], graded["solve_elapsed_ms"])
            self.assertTrue(graded["baseline_oracle"]["valid"], graded["baseline_oracle"])
            self.assertTrue(graded["resolved"], graded)
            self.assertEqual(graded["trace_audit"]["status"], "clean")
            self.assertEqual(pulls, [runner._swebench_image_name(iid) for iid in (blocked, _INSTANCE)])
            self.assertEqual(removed, ["baseline", "first-check", "second-check", "grader"])
            self.assertFalse(active)
            patch = (run_dir / graded["patch_file"]).read_bytes()
            self.assertEqual(graded["patch_bytes"], len(patch))
            self.assertEqual(applied, [
                ("baseline", _TEST_PATCH.encode()), ("first-check", patch), ("second-check", patch),
                ("grader", patch), ("grader", _TEST_PATCH.encode()),
            ])
            predictions = [json.loads(line) for line in (run_dir / "predictions.jsonl").read_bytes().splitlines()]
            self.assertEqual([p["instance_id"] for p in predictions], [missing, blocked, _INSTANCE])
            self.assertEqual(predictions[-1]["model_patch"].encode("utf-8", "surrogateescape"), patch)
            self.assertFalse((run_dir / "results.json.new").exists())

            replay = Path(td) / "replay"
            fake_extraction(None, replay)
            subprocess.run(["git", "apply", "-"], cwd=replay, input=patch, capture_output=True, check=True)
            self.assertEqual((replay / "app.dat").read_bytes(), expected)
            self.assertEqual((replay / "added.py").read_bytes(), b"added = True\n")
            self.assertFalse((replay / "generated.out").exists())

    def test_interruption_retains_full_plan_and_does_not_run_pending_cases(self):
        pending = "example__project-2"
        pulled = []

        def interrupt(args, **kwargs):
            pulled.append(args)
            raise KeyboardInterrupt

        with (
            tempfile.TemporaryDirectory(dir=runner.REPO_ROOT) as td,
            mock.patch.object(runner, "load_dotenv"),
            mock.patch.object(runner, "_git_head_sha", return_value="offline-test"),
            mock.patch.object(runner, "fetch_swebench_instances", return_value=[
                _case(), {**_case(), "instance_id": pending},
            ]),
            mock.patch.object(runner, "_run_cmd", side_effect=interrupt),
            mock.patch.object(runner, "HybridAgentRunner") as agent,
            redirect_stdout(io.StringIO()),
        ):
            rc = runner.main([
                "--skip-preflight", "--output-dir", td, "--instances", _INSTANCE, pending,
            ])
            self.assertEqual(rc, 130)
            self.assertEqual(pulled, [["docker", "pull", runner._swebench_image_name(_INSTANCE)]])
            agent.assert_not_called()
            payload = json.loads((Path(td) / "results.json").read_bytes())
            self.assertEqual(payload["meta"]["run_status"], "interrupted")
            self.assertEqual(payload["summary"]["total_n"], 2)
            first, second = payload["cases"]
            self.assertEqual(first["status"], "interrupted")
            self.assertIsNotNone(first["wall_elapsed_ms"])
            self.assertIsNone(first["solve_elapsed_ms"])
            self.assertEqual(second["status"], "not_run")
            self.assertIsNone(second["wall_elapsed_ms"])

    def test_failed_fetch_persists_unattempted_plan(self):
        planned = [_INSTANCE, "example__project-2"]
        with (
            tempfile.TemporaryDirectory(dir=runner.REPO_ROOT) as td,
            mock.patch.object(runner, "load_dotenv"),
            mock.patch.object(runner, "_git_head_sha", return_value="offline-test"),
            mock.patch.object(runner, "fetch_swebench_instances") as fetch,
            mock.patch.object(runner, "_run_cmd") as shell,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            result_path = Path(td) / "results.json"

            def unavailable(_ids):
                initial = json.loads(result_path.read_bytes())
                self.assertEqual(initial["meta"]["planned_instance_ids"], planned)
                self.assertEqual(initial["summary"]["pending_n"], 2)
                raise OSError("dataset unavailable")

            fetch.side_effect = unavailable
            self.assertEqual(runner.main([
                "--skip-preflight", "--output-dir", td, "--instances", *planned,
            ]), 1)
            final = json.loads(result_path.read_bytes())
            self.assertEqual(final["meta"]["run_status"], "fetch_failed")
            self.assertEqual(final["summary"]["total_n"], 2)
            self.assertEqual(final["summary"]["not_run_n"], 2)
            self.assertEqual(final["summary"]["wall_latency_sample_n"], 0)
            shell.assert_not_called()

    def test_manifest_validation_only_reports_digest_and_rejects_unpinned_roles(self):
        manifest = {
            "schema_version": 1,
            "dataset": "example/benchmark",
            "dataset_revision": "a" * 40,
            "images": {"pinned": f"example/evaluation@sha256:{'b' * 64}"},
            "cases": {"blinded-case": {"image": "pinned", "revision": "c" * 40}},
            "splits": {"dev": [], "held-out": ["blinded-case"], "release": []},
            "budgets": {"max_orch_turns": 3, "max_worker_turns": 2, "max_elapsed_sec": 30},
            "provenance": {"harness_sha": "d" * 40, "tool_profile_hash": "e" * 64, "seed": 3},
        }
        with (
            tempfile.TemporaryDirectory(dir=runner.REPO_ROOT) as td,
            mock.patch.object(runner, "load_dotenv") as dotenv,
            mock.patch.object(runner, "run_preflight") as preflight,
            mock.patch.object(runner, "fetch_swebench_instances") as fetch,
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            path = Path(td) / "manifest.json"
            data = json.dumps(manifest).encode()
            path.write_bytes(data)
            self.assertEqual(runner.main(["--check-manifest", str(path)]), 0)
            self.assertIn(f"sha256={sha256(data).hexdigest()} dev=0 held-out=1 release=0", stdout.getvalue())

            for role in ("held-out", "release"):
                with self.assertRaises(SystemExit) as exc:
                    runner.main(["--slice-role", role])
                self.assertEqual(exc.exception.code, 2)
            manifest["splits"]["dev"].append("blinded-case")
            path.write_bytes(json.dumps(manifest).encode())
            with self.assertRaises(SystemExit) as exc:
                runner.main(["--check-manifest", str(path)])
            self.assertEqual(exc.exception.code, 2)
            dotenv.assert_not_called()
            preflight.assert_not_called()
            fetch.assert_not_called()
            self.assertNotIn("blinded-case", stdout.getvalue() + stderr.getvalue())
