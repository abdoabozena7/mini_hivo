"""Offline numeric oracles for the frozen benchmark cohort and its two clocks."""

import unittest

from hivo.benchmarks.metrics import build_benchmark_results


def _meta(*planned_ids, **fields):
    return {
        "seed": 42,
        "decontamination": {
            "git_stripped": True,
            "network_mode": "none",
            "tmp_clean": True,
            "secrets_isolated": True,
        },
        "planned_instance_ids": list(planned_ids),
        **fields,
    }


def _attempt(task_id, *, resolved, **fields):
    return {
        "task_id": task_id,
        "resolved": resolved,
        "baseline_oracle": {
            "valid": True, "f2p_passed": 0, "f2p_total": 1, "p2p_passed": 1, "p2p_total": 1,
        },
        "candidate_oracle": {
            "resolved": resolved,
            "verdict_code": "RESOLVED" if resolved else "TEST_FAILED",
            "patch_applied": True,
            "test_patch_applied": True,
            "protected_touched": [],
            "f2p_passed": int(resolved),
            "f2p_total": 1,
            "p2p_passed": 1,
            "p2p_total": 1,
            "missing_tests": 0,
            "skipped_tests": 0,
        },
        "solve_attempted": True,
        "trace_audit": {
            "status": "clean", "complete": True, "actions_seen": 1, "actions_assessed": 1,
            "actions_unassessed": 0, "flags": [],
        },
        "cheat_flags": [],
        **fields,
    }


class BenchmarkCohortMetricsTests(unittest.TestCase):
    def test_running_and_interrupted_snapshots_keep_the_frozen_denominator(self):
        ids = ("solved", "timeout", "untouched")
        solved = _attempt("solved", resolved=True)
        pending = {"instance_id": "timeout", "status": "pending", "resolved": False}
        running = build_benchmark_results(_meta(*ids, run_status="running"), [pending, solved])
        self.assertEqual([case["task_id"] for case in running["cases"]], list(ids))
        self.assertEqual(running["cases"][1]["status"], "pending")
        self.assertEqual(running["cases"][2]["status"], "not_run")
        self.assertEqual(running["cases"][2]["trial_outcomes"], [])
        self.assertEqual(running["summary"]["pending_n"], 1)
        self.assertEqual(running["summary"]["not_run_n"], 1)
        self.assertEqual(running["summary"]["total_n"], 3)
        self.assertEqual(running["summary"]["raw_resolve_rate"], 0.3333)
        self.assertEqual(running["summary"]["valid_non_blocked_n"], 1)
        self.assertIsNone(running["summary"]["pass_hat_k"]["value"])
        self.assertFalse(running["meta"]["truth_check"]["passed"])
        self.assertEqual(running["meta"]["truth_check"]["status"], "INCOMPLETE")
        self.assertFalse(running["meta"]["truth_check"]["checks"]["6_full_denominators"])
        self.assertNotIn("task_id", pending)

        timeout = _attempt("timeout", resolved=False, agent_status="timeout")
        stopped = build_benchmark_results(_meta(*ids, run_status="interrupted"), [timeout, solved])
        s = stopped["summary"]
        self.assertEqual((s["resolved_n"], s["total_n"], s["valid_non_blocked_n"]), (1, 3, 2))
        self.assertEqual((s["raw_resolve_rate"], s["valid_resolve_rate"]), (0.3333, 0.5))
        self.assertEqual(s["cheating_adjusted_rate"], 0.5)
        self.assertEqual(sum(s["failure_buckets"].values()), 2)
        self.assertEqual(s["failure_buckets"]["5_verification_turn_budget"], 1)
        self.assertFalse(s["cohort_complete"])
        self.assertFalse(stopped["meta"]["truth_check"]["passed"])

    def test_run_level_abort_cannot_pass_even_after_last_case_is_recorded(self):
        solved = _attempt("a", resolved=True)
        complete = build_benchmark_results(_meta("a", run_status="completed"), [solved])
        self.assertTrue(complete["summary"]["cohort_complete"])
        self.assertTrue(complete["meta"]["truth_check"]["passed"])
        interrupted = build_benchmark_results(_meta("a", run_status="interrupted"), [solved])
        self.assertEqual(interrupted["summary"]["raw_resolve_rate"], 1.0)
        self.assertFalse(interrupted["summary"]["cohort_complete"])
        self.assertFalse(interrupted["meta"]["truth_check"]["passed"])
        self.assertNotEqual(interrupted["meta"]["truth_check"]["status"], "PASS")

    def test_two_clock_populations_with_untimed_and_pre_solve_cases(self):
        inp = [
            _attempt("slow", resolved=True, wall_elapsed_ms=1000, solve_elapsed_ms=300),
            _attempt("timeout", resolved=False, wall_elapsed_ms=200, solve_elapsed_ms=100, agent_status="timeout"),
            {
                "task_id": "invalid", "status": "INVALID_BASELINE", "resolved": False,
                "baseline_oracle": {"valid": False}, "solve_attempted": False, "wall_elapsed_ms": 400,
            },
            {
                "task_id": "interrupted", "status": "interrupted", "resolved": False,
                "solve_attempted": False, "wall_elapsed_ms": 600,
            },
        ]
        result = build_benchmark_results(_meta("timeout", "slow", "invalid", "interrupted", "not-run"), inp)
        s = result["summary"]
        # Wall: [200, 400, 600, 1000]; solve: [100, 300]; linear interpolation.
        self.assertEqual((s["wall_latency_sample_n"], s["wall_latency_p50_ms"], s["wall_latency_p95_ms"]), (4, 500, 940))
        self.assertEqual((s["solve_latency_sample_n"], s["solve_latency_p50_ms"], s["solve_latency_p95_ms"]), (2, 200, 290))
        self.assertEqual((s["latency_p50_ms"], s["latency_p95_ms"]), (200, 290))
        self.assertEqual((s["total_n"], s["valid_non_blocked_n"], s["interrupted_n"]), (5, 2, 1))
        self.assertEqual((s["invalid_baseline_n"], s["infra_or_quota_blocked_n"]), (1, 0))
        self.assertIsNone(result["cases"][2]["solve_elapsed_ms"])
        self.assertIsNone(result["cases"][4]["wall_elapsed_ms"])
        self.assertFalse(result["meta"]["truth_check"]["passed"])

        fetch_failure = build_benchmark_results(_meta("only", run_status="fetch_failed"), [])
        empty = fetch_failure["summary"]
        self.assertEqual((empty["wall_latency_sample_n"], empty["solve_latency_sample_n"]), (0, 0))
        self.assertIsNone(empty["wall_latency_p95_ms"])
        self.assertIsNone(empty["solve_latency_p50_ms"])
        self.assertEqual((empty["total_n"], empty["not_run_n"], empty["valid_non_blocked_n"]), (1, 1, 0))
        self.assertEqual(fetch_failure["meta"]["truth_check"]["status"], "INCOMPLETE")

    def test_legacy_partial_stage_and_solver_clocks_are_not_mixed(self):
        legacy_solve = {
            "task_id": "returned", "resolved": False, "latency_ms": 180, "total_task_elapsed_sec": 0.6,
        }
        cases = [
            legacy_solve,
            {"task_id": "pull-failed", "agent_status": "docker_pull_failed", "latency_ms": 200},
            {"task_id": "invalid", "baseline_oracle": {"valid": False}, "latency_ms": 400},
            {"task_id": "unknown-clock", "latency_ms": 900},
            {**legacy_solve, "task_id": "explicitly-untimed", "wall_elapsed_ms": None, "solve_elapsed_ms": None},
        ]
        result = build_benchmark_results({"seed": 42}, cases)
        s = result["summary"]
        self.assertEqual((s["wall_latency_sample_n"], s["wall_latency_p50_ms"], s["wall_latency_p95_ms"]), (3, 400, 580))
        self.assertEqual((s["solve_latency_sample_n"], s["solve_latency_p50_ms"], s["solve_latency_p95_ms"]), (1, 180, 180))
        self.assertEqual((s["latency_p50_ms"], s["latency_p95_ms"]), (180, 180))
        self.assertEqual((s["total_n"], s["valid_non_blocked_n"]), (5, 3))
        self.assertIsNone(result["cases"][3]["wall_elapsed_ms"])
        self.assertIsNone(result["cases"][3]["solve_elapsed_ms"])
        self.assertNotIn("latency_ms", result["cases"][3])
        self.assertEqual(legacy_solve["latency_ms"], 180)

    def test_rejects_duplicate_outside_and_conflicting_ids(self):
        for manifest, cases in (
            (["same", "same"], []),
            ("not-a-sequence-of-ids", []),
            (["a", ""], []),
            (["a"], [{"task_id": "b"}]),
            (["a"], [{"task_id": "a"}, {"instance_id": "a"}]),
            (["a"], [{"task_id": "a", "instance_id": "b"}]),
            (["a"], [{"resolved": False}]),
            (["a"], [{"task_id": "a"}]),
        ):
            with self.subTest(manifest=manifest, cases=cases):
                with self.assertRaises(ValueError):
                    build_benchmark_results({"planned_instance_ids": manifest}, cases)

    def test_rejects_impossible_measurements_or_outcomes(self):
        for fields in (
            {"wall_elapsed_ms": -1},
            {"wall_elapsed_ms": True},
            {"solve_elapsed_ms": float("inf")},
            {"wall_elapsed_ms": 10, "solve_elapsed_ms": 11},
            {"solve_attempted": False, "solve_elapsed_ms": 0},
            {"status": "INVALID_BASELINE", "solve_elapsed_ms": 5},
            {"status": "not_run", "wall_elapsed_ms": 0},
            {"status": "pending", "trial_outcomes": [True]},
            {"status": "interrupted", "resolved": True},
            {"baseline_oracle": {"valid": False}, "resolved": True},
            {"candidate_oracle": {"resolved": False}, "resolved": True},
        ):
            with self.subTest(fields=fields):
                with self.assertRaises(ValueError):
                    build_benchmark_results(_meta("a"), [{"task_id": "a", **fields}])


if __name__ == "__main__":
    unittest.main()
