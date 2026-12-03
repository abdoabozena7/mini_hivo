"""Unit tests for the 24-Frontier-Agent Concurrency Gate & Seat-Drop Guard."""

from __future__ import annotations

import unittest

from hivo.desktop.concurrency_gate import (
    AgentSeatRecord,
    SeatWriteAdmissionGuard,
    validate_concurrency_ledger,
)


def _make_seat(
    idx: int,
    *,
    model: str = "gpt-6.2-sol",
    effort: str = "max",
    status: str = "completed",
    start: float | None = 1000.0,
    end: float | None = 1015.0,
    exec_id: str | None = None,
) -> AgentSeatRecord:
    return AgentSeatRecord(
        seat_id=f"seat-{idx:02d}",
        execution_id=exec_id if exec_id is not None else f"exec-uuid-{idx:02d}",
        model=model,
        reasoning_effort=effort,
        task_summary=f"Implement and verify Track {idx:02d} contract and boundaries",
        status=status,
        started_at_epoch=start,
        finished_at_epoch=end,
    )


class ConcurrencyGateTests(unittest.TestCase):
    def test_passes_with_24_overlapping_frontier_agents(self) -> None:
        records = [
            _make_seat(
                i,
                model="gpt-6.2-sol" if i % 2 == 0 else "claude-sonnet-5.5",
                effort="max",
                start=1000.0 + (i * 0.1),
                end=1020.0,
            )
            for i in range(1, 25)
        ]
        verdict = validate_concurrency_ledger(records)
        self.assertTrue(verdict.passed)
        self.assertIsNone(verdict.error_code)
        self.assertEqual(verdict.qualified_count, 24)
        self.assertGreater(verdict.overlap_duration_sec, 15.0)

    def test_rejects_23_agents(self) -> None:
        records = [_make_seat(i) for i in range(1, 24)]
        verdict = validate_concurrency_ledger(records)
        self.assertFalse(verdict.passed)
        self.assertEqual(verdict.error_code, "COUNT_BELOW_24")

    def test_rejects_model_below_frontier_floor(self) -> None:
        records = [_make_seat(i) for i in range(1, 24)]
        records.append(_make_seat(24, model="claude-haiku-5.5", effort="max"))
        verdict = validate_concurrency_ledger(records)
        self.assertFalse(verdict.passed)
        self.assertEqual(verdict.error_code, "MODEL_BELOW_FLOOR")

        records_low_effort = [_make_seat(i) for i in range(1, 24)]
        records_low_effort.append(_make_seat(24, model="gpt-6.2-sol", effort="low"))
        verdict2 = validate_concurrency_ledger(records_low_effort)
        self.assertFalse(verdict2.passed)
        self.assertEqual(verdict2.error_code, "MODEL_BELOW_FLOOR")

    def test_rejects_sequential_non_overlapping_requests(self) -> None:
        records = []
        for batch in range(4):
            for j in range(6):
                idx = batch * 6 + j + 1
                records.append(
                    _make_seat(
                        idx,
                        start=1000.0 + batch * 20.0,
                        end=1010.0 + batch * 20.0,
                    )
                )
        verdict = validate_concurrency_ledger(records)
        self.assertFalse(verdict.passed)
        self.assertEqual(verdict.error_code, "NO_CONCURRENT_OVERLAP")

    def test_rejects_queued_or_waiting_sessions(self) -> None:
        records = [_make_seat(i) for i in range(1, 21)]
        for i in range(21, 25):
            records.append(_make_seat(i, status="queued", start=None, end=None))
        verdict = validate_concurrency_ledger(records)
        self.assertFalse(verdict.passed)
        self.assertEqual(verdict.error_code, "QUEUED_NOT_ACTIVE")

    def test_seat_drop_halts_writes_at_safe_checkpoint_until_replenished(self) -> None:
        guard = SeatWriteAdmissionGuard(required_seats=24)
        with self.assertRaises(PermissionError):
            guard.assert_can_admit_write("hivo/server/app.py")

        records = [_make_seat(i) for i in range(1, 25)]
        verdict = guard.register_verified_wave(records, checkpoint_id="ckpt-wave1-ready")
        self.assertTrue(verdict.passed)
        self.assertTrue(guard.writes_allowed)
        guard.assert_can_admit_write("hivo/server/app.py")

        guard.mark_seat_dropped("seat-12", safe_checkpoint_id="ckpt-after-step-7")
        self.assertFalse(guard.writes_allowed)
        self.assertEqual(guard.last_safe_checkpoint_id, "ckpt-after-step-7")
        with self.assertRaises(PermissionError):
            guard.assert_can_admit_write("hivo/server/app.py")

        replenished = [r for r in records if r.seat_id != "seat-12"] + [
            _make_seat(25, exec_id="exec-replacement-25")
        ]
        verdict2 = guard.register_verified_wave(replenished, checkpoint_id="ckpt-replenished")
        self.assertTrue(verdict2.passed)
        self.assertTrue(guard.writes_allowed)
        guard.assert_can_admit_write("hivo/server/app.py")


if __name__ == "__main__":
    unittest.main()
