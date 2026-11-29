"""Controlled, offline checks of paired schedules and result accounting."""

from __future__ import annotations

from collections import Counter
from itertools import combinations
import json
from types import MappingProxyType
import unittest

from hivo.benchmarks.manifest import (
    BenchmarkBudgets,
    BenchmarkCase,
    BenchmarkManifest,
    BenchmarkProvenance,
)
from hivo.benchmarks.paired import PairedAttempt, run_paired_cohort


_ARMS = ("control", "treatment")


def _manifest(*ids: str, seed: int = 42) -> BenchmarkManifest:
    return BenchmarkManifest(
        dataset="synthetic/paired",
        dataset_revision="a" * 40,
        images=MappingProxyType({"fixture": "example.invalid/fixture@sha256:" + "b" * 64}),
        cases=MappingProxyType({
            case_id: BenchmarkCase("fixture", "c" * 40) for case_id in ("dev-only", *ids)
        }),
        splits=MappingProxyType({"dev": ("dev-only",), "held-out": ids, "release": ()}),
        budgets=BenchmarkBudgets(4, 0, 3.0),
        provenance=BenchmarkProvenance("d" * 40, "e" * 64, seed),
        sha256="f" * 64,
    )


class BenchmarkPairedCohortTests(unittest.TestCase):
    def test_exact_frozen_scope_with_counterbalanced_equal_budget_trials(self) -> None:
        ids = ("task-9", "task-2", "task-7")
        manifest = _manifest(*ids)
        calls: list[PairedAttempt] = []

        def evaluate(attempt: PairedAttempt):
            calls.append(attempt)
            return "fail" if attempt.arm == "control" else "pass"

        report = run_paired_cohort(manifest, "held-out", _ARMS, evaluate, trials=2).to_dict()
        expected_matches = [(case_id, trial) for case_id in ids for trial in (1, 2)]
        matched_seeds = []
        orders = []
        self.assertEqual(len(calls), 12)
        for i, match in enumerate(expected_matches):
            first, second = calls[2 * i:2 * i + 2]
            self.assertEqual((first.case_id, first.trial), match)
            self.assertEqual((second.case_id, second.trial), match)
            self.assertEqual(first.seed, second.seed)
            self.assertIs(first.budgets, manifest.budgets)
            self.assertIs(second.budgets, manifest.budgets)
            matched_seeds.append(first.seed)
            orders.append((first.arm, second.arm))
        self.assertEqual(len(set(matched_seeds)), len(expected_matches))
        for first, second in zip(orders[::2], orders[1::2]):
            self.assertCountEqual(first, _ARMS)
            self.assertEqual(first, second[::-1])

        self.assertEqual([case["task_id"] for case in report["cases"]], list(ids))
        self.assertEqual(report["meta"]["manifest_sha256"], manifest.sha256)
        self.assertEqual(report["summary"]["planned_attempt_n"], 12)
        self.assertEqual(report["summary"]["arms"]["control"]["counts"]["fail"], 6)
        self.assertEqual(report["summary"]["pairs"][0]["left_fail_right_pass_n"], 6)

    def test_multi_arm_order_is_seeded_and_balances_positions_and_precedence(self) -> None:
        for arms in (("a", "b", "c"), ("a", "b", "c", "d")):
            with self.subTest(arms=arms):
                ids = tuple(f"task-{i}" for i in range(len(arms) * 2))

                def schedule(seed: int):
                    report = run_paired_cohort(
                        _manifest(*ids, seed=seed), "held-out", arms, lambda _: "fail"
                    ).to_dict()
                    matches = [case["trials"][0] for case in report["cases"]]
                    return (
                        [tuple(row["arm"] for row in match["attempts"]) for match in matches],
                        [match["seed"] for match in matches],
                    )

                orders, seeds = schedule(42)
                self.assertEqual(schedule(42), (orders, seeds))
                other_orders, other_seeds = schedule(1337)
                self.assertNotEqual(other_orders, orders)
                self.assertNotEqual(other_seeds, seeds)
                for position in range(len(arms)):
                    self.assertEqual(Counter(order[position] for order in orders), dict.fromkeys(arms, 2))
                for left, right in combinations(arms, 2):
                    self.assertEqual(
                        sum(order.index(left) < order.index(right) for order in orders),
                        len(orders) // 2,
                    )

    def test_full_joint_denominator_includes_missing_and_invalid_outcomes(self) -> None:
        expected = {
            "a": ("pass", "pass"),
            "b": ("pass", "fail"),
            "c": ("fail", "pass"),
            "d": ("fail", "fail"),
            "e": ("blocked", "pass"),
            "f": ("unstarted", "raise"),
            "g": (True, "unstarted"),
        }

        def evaluate(attempt: PairedAttempt):
            status = expected[attempt.case_id][_ARMS.index(attempt.arm)]
            if status == "raise":
                raise RuntimeError("private evaluator detail")
            return status

        report = run_paired_cohort(_manifest(*expected), "held-out", _ARMS, evaluate).to_dict()
        summary = report["summary"]
        self.assertEqual(summary["planned_case_n"], 7)
        self.assertEqual(summary["planned_match_n"], 7)
        self.assertEqual(summary["planned_attempt_n"], 14)
        left, right = (summary["arms"][arm] for arm in _ARMS)
        self.assertEqual(left["counts"], {"pass": 2, "fail": 2, "blocked": 2, "unstarted": 1})
        self.assertEqual(right["counts"], {"pass": 3, "fail": 2, "blocked": 1, "unstarted": 1})
        self.assertEqual(left["pass_rate"], 2 / 7)
        self.assertEqual(right["pass_rate"], 3 / 7)
        pair, = summary["pairs"]
        self.assertEqual(pair["planned_n"], 7)
        for field in ("both_pass_n", "both_fail_n", "left_pass_right_fail_n", "left_fail_right_pass_n"):
            self.assertEqual(pair[field], 1)
        self.assertEqual(pair["incomplete_n"], 3)
        self.assertEqual(pair["status_counts"]["blocked"]["pass"], 1)
        self.assertEqual(pair["status_counts"]["unstarted"]["blocked"], 1)
        self.assertEqual(pair["status_counts"]["blocked"]["unstarted"], 1)
        self.assertEqual(
            sum(sum(counts.values()) for counts in pair["status_counts"].values()), 7
        )
        errors = {
            (case["task_id"], row["arm"]): row["error_type"]
            for case in report["cases"]
            for row in case["trials"][0]["attempts"]
            if row["error_type"]
        }
        self.assertEqual(errors, {("f", "treatment"): "RuntimeError", ("g", "control"): "InvalidOutcome"})
        serialized = json.dumps(report)
        self.assertEqual(json.loads(serialized), report)
        self.assertNotIn("private evaluator detail", serialized)

    def test_interrupt_stops_dispatch_without_dropping_planned_slots(self) -> None:
        calls: list[PairedAttempt] = []

        def evaluate(attempt: PairedAttempt):
            calls.append(attempt)
            if len(calls) == 2:
                raise KeyboardInterrupt
            return "pass"

        report = run_paired_cohort(_manifest("b", "a"), "held-out", _ARMS, evaluate, trials=2)
        self.assertTrue(report.interrupted)
        self.assertEqual(len(calls), 2)
        self.assertEqual([row.status for row in report.attempts], ["pass", "blocked", *(["unstarted"] * 6)])
        self.assertEqual(report.attempts[1].error_type, "KeyboardInterrupt")
        summary = report.to_dict()["summary"]
        self.assertEqual(summary["planned_attempt_n"], 8)
        self.assertEqual(summary["pairs"][0]["incomplete_n"], 4)

    def test_invalid_requests_never_dispatch_and_empty_split_does_not_fall_back(self) -> None:
        manifest = _manifest("held-out-only")
        calls: list[PairedAttempt] = []
        for role, arms, trials in (
            ("calibration", _ARMS, 1),
            ("held-out", "ab", 1),
            ("held-out", {"a", "b"}, 1),
            ("held-out", ("a",), 1),
            ("held-out", ("a", "a"), 1),
            ("held-out", ("a", ""), 1),
            ("held-out", ("a", " "), 1),
            ("held-out", _ARMS, True),
            ("held-out", _ARMS, 0),
        ):
            with self.subTest(role=role, arms=arms, trials=trials), self.assertRaises(ValueError):
                run_paired_cohort(manifest, role, arms, calls.append, trials=trials)

        report = run_paired_cohort(manifest, "release", _ARMS, calls.append).to_dict()
        self.assertEqual(calls, [])
        self.assertEqual(report["cases"], [])
        self.assertEqual(report["summary"]["pairs"][0]["planned_n"], 0)
        self.assertIsNone(report["summary"]["arms"]["control"]["pass_rate"])
