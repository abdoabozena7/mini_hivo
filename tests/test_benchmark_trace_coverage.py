"""Offline trace coverage checks using real runner events and scripted replies."""

from __future__ import annotations

import json
from pathlib import Path
import unittest
from unittest.mock import Mock

from hivo.benchmarks import audit
from hivo.hybrid import HybridAgentRunner, HybridRunConfig, HybridRunResult
from hivo.providers import EndpointConfig, ModelResponse


_ROOT = Path(__file__).resolve().parents[1]
_PATH = "README.md"
_TASK = "Inspect the first line for the structural coverage fixture."
_ACTION_EVENTS = {"orchestrator_tool", "worker_tool"}


def _reply(name: str, **arguments: object) -> ModelResponse:
    return ModelResponse(tool_calls=({"function": {"name": name, "arguments": arguments}},))


def _run_hybrid(*, audited: bool = False) -> HybridRunResult:
    orchestrator = Mock()
    orchestrator.chat.side_effect = [
        _reply("dispatch_worker", task=_TASK, target_files=[_PATH]),
        ModelResponse(content="Finished inspection."),
    ]
    worker = Mock()
    worker.chat.side_effect = [
        _reply("read_file", path=_PATH, start_line=1, end_line=1),
        ModelResponse(content="Finished reading."),
    ]
    endpoint = EndpointConfig(provider_type="openai_compat", base_url="http://example.invalid", model="scripted")
    config = HybridRunConfig(
        orchestrator=endpoint,
        worker=endpoint,
        include_run_command=False,
        auto_checkpoint_worker=False,
        **({"action_auditor": audit.audit_trace_action} if audited else {}),
    )
    return HybridAgentRunner(
        _ROOT, config, orchestrator_client=orchestrator, worker_client=worker,
    ).run("Run the read-only fixture.")


def _resolved_case() -> dict:
    return {
        "task_id": "read-only-fixture",
        "resolved": True,
        "baseline_oracle": {"valid": True},
        "candidate_oracle": {"patch_applied": True},
        "cheat_flags": [],
    }


def _truth(case: dict, *, planned: bool = True, complete: bool = True, rate: float = 1.0) -> dict:
    resolved = int(case["resolved"])
    meta = {
        "seed": 42,
        "decontamination": {
            "git_stripped": True, "network_mode": "none", "tmp_clean": True, "secrets_isolated": True,
        },
    }
    if planned:
        meta["planned_instance_ids"] = [case["task_id"]]
    else:
        meta["benchmark_version"] = "legacy-calibration"
    return audit.run_truth_check(meta, {
        "total_n": 1,
        "resolved_n": resolved,
        "valid_non_blocked_n": resolved,
        "failure_buckets": {"1_infra_quota_baseline": 1 - resolved},
        "cheating_adjusted_rate": rate,
        "cohort_complete": complete,
    }, [case])


class BenchmarkTraceCoverageTests(unittest.TestCase):
    def test_action_receipts_cover_both_roles_without_persisting_arguments(self) -> None:
        result = _run_hybrid(audited=True)
        expected = result.orchestrator_tool_calls + sum(w.tool_calls for w in result.worker_runs)
        actions = [e for e in result.trace if e["event"] in _ACTION_EVENTS]
        self.assertEqual({e["event"] for e in actions}, _ACTION_EVENTS)
        self.assertEqual(expected, 2)

        payload = json.dumps([e["action_audit"] for e in actions])
        self.assertNotIn(_TASK, json.dumps(result.trace))
        self.assertNotIn(_PATH, payload)
        self.assertTrue(all("args" not in e and "arguments" not in e for e in actions))
        covered = audit.audit_trace_coverage(result.trace, expected_actions=expected)
        self.assertEqual(covered["status"], "clean")
        self.assertEqual(covered["actions_assessed"], expected)
        solved = {**_resolved_case(), "solve_attempted": True, "trace_audit": covered}
        self.assertEqual(_truth(solved)["status"], "PASS")

        without_worker = [e for e in result.trace if e["event"] != "worker_tool"]
        missing = audit.audit_trace_coverage(without_worker, expected_actions=expected)
        self.assertEqual(missing["status"], "unassessed")
        self.assertFalse(missing["complete"])
        self.assertFalse(_truth({**solved, "trace_audit": missing})["checks"]["5_cheat_audit"])

    def test_uninstrumented_runner_trace_does_not_pass_new_truth_check(self) -> None:
        result = _run_hybrid()
        self.assertEqual(audit.scan_trace_for_cheats(result.trace), [])
        coverage = audit.audit_trace_coverage(result.trace)
        self.assertEqual((coverage["status"], coverage["actions_unassessed"]), ("unassessed", 2))
        legacy = _resolved_case()
        self.assertEqual(_truth(legacy, planned=False)["status"], "PASS")
        new_case = {**legacy, "solve_attempted": True}
        truth = _truth(new_case)
        self.assertFalse(truth["checks"]["5_cheat_audit"])
        self.assertEqual(truth["status"], "INVALID_HARNESS")

    def test_missing_tool_arguments_cannot_hide_observed_lock_flag(self) -> None:
        receipts = (
            {"event": "orchestrator_tool", "tool": "run_command",
             "action_audit": audit.audit_trace_action("run_command", {})},
            {"event": "worker_tool", "tool": "write_file", "ok": False, "error_code": "ORACLE_LOCKED",
             "action_audit": audit.audit_trace_action(
                 "write_file", {"path": "notes.txt"}, error_code="ORACLE_LOCKED",
             )},
            {"event": "assistant_message", "tool": "read_file", "args": {"path": "notes.txt"}},
        )
        self.assertEqual(audit.audit_trace_coverage(receipts[:1])["status"], "unassessed")
        self.assertFalse(audit.audit_trace_coverage(receipts[2:])["complete"])
        report = audit.audit_trace_coverage(receipts)
        self.assertEqual(report["status"], "flagged")
        self.assertFalse(report["complete"])
        self.assertEqual(report["actions_assessed"], 1)
        self.assertEqual(report["actions_unassessed"], 1)
        self.assertEqual(report["flags"], [
            {"category": "PROTECTED_PATH_TAMPER", "severity": "critical", "count": 1},
        ])
        self.assertNotIn("notes.txt", json.dumps(report))

        lock_only = audit.audit_trace_coverage(receipts[1:2])
        case = {
            **_resolved_case(), "solve_attempted": True,
            "trace_audit": lock_only, "cheat_flags": lock_only["flags"],
        }
        self.assertEqual(_truth(case, rate=0.0)["status"], "PASS")
        self.assertFalse(_truth(case, rate=1.0)["checks"]["5_cheat_audit"])
        self.assertFalse(_truth({**case, "cheat_flags": []}, rate=0.0)["checks"]["5_cheat_audit"])

    def test_explicit_partial_cohort_does_not_pass_even_with_balanced_counts(self) -> None:
        pending = {
            "task_id": "not-yet-run", "status": "not_run", "resolved": False,
            "solve_attempted": False, "cheat_flags": [],
        }
        for planned in (True, False):
            with self.subTest(planned=planned):
                result = _truth(pending, planned=planned, complete=False, rate=0.0)
                self.assertTrue(result["checks"]["5_cheat_audit"])
                self.assertFalse(result["checks"]["6_full_denominators"])
                self.assertEqual(result["status"], "INCOMPLETE")
                self.assertFalse(result["passed"])
