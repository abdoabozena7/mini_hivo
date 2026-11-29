import unittest

from scripts.run_swebench_hybrid import _solve_diagnostics


class SolveDiagnosticsTests(unittest.TestCase):
    def test_retains_typed_earliest_failure_and_counts_schema_events_once(self):
        first, count = _solve_diagnostics((
            {"event": "run_started"},
            {"event": "worker_tool", "turn": 1, "dispatch_index": 2, "ok": False,
             "error_code": "TOOL_SCHEMA_ERROR", "error": "private tool observation"},
            {"event": "worker_finished", "turns": 2, "dispatch_index": 2,
             "status": "failed", "error_code": "TOOL_SCHEMA_ERROR"},
            {"event": "orchestrator_provider_error", "turn": 4, "error": "private response"},
        ))
        self.assertEqual(count, 1)
        self.assertEqual(first, {
            "status": "tool_failed", "tier": "worker", "turn": 1,
            "error_code": "TOOL_SCHEMA_ERROR", "dispatch_index": 2,
        })

    def test_does_not_invent_error_or_preserve_unstructured_fields(self):
        self.assertEqual(_solve_diagnostics(({"event": "worker_tool", "ok": True},)), (None, 0))
        first, count = _solve_diagnostics((
            {"event": "orchestrator_tool", "ok": False, "error_code": "raw description with spaces", "turn": "2"},
        ))
        self.assertEqual(count, 0)
        self.assertIsNone(first["error_code"])
        self.assertIsNone(first["turn"])
