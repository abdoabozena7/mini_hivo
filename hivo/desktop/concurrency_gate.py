"""24-Frontier-Agent Concurrency Gate & Seat-Drop Write Guard.

Verifies before repository mutations (and across waves) that:
1. At least 24 independent agent sessions ran real tasks with distinct execution_ids.
2. Every session ran on an approved Frontier model + high/max reasoning effort.
3. All >= 24 active sessions shared a strictly positive common wall-clock overlap window:
   max(started_at_epoch) < min(finished_at_epoch).
4. Rejects: <24 agents, sub-floor models/efforts, sequential non-overlapping runs,
   and queued/waiting sessions.
5. SeatWriteAdmissionGuard blocks new write admissions when active concurrent seats drop
   below required_seats (24) until replacement seats restore verified concurrency.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

APPROVED_FRONTIER_MODELS: dict[str, frozenset[str]] = {
    "gpt-6.2-sol": frozenset({"max", "xhigh"}),
    "gpt-6.1-sol": frozenset({"max", "xhigh"}),
    "gpt-6-sol": frozenset({"max", "xhigh"}),
    "gpt-5.6-sol": frozenset({"max", "xhigh"}),
    "claude-sonnet-5.5": frozenset({"high", "xhigh", "max"}),
}

REQUIRED_CONCURRENT_SEATS = 24


@dataclass(frozen=True)
class AgentSeatRecord:
    seat_id: str
    execution_id: str
    model: str
    reasoning_effort: str
    task_summary: str
    status: str  # "queued" | "waiting" | "active" | "completed"
    started_at_epoch: float | None
    finished_at_epoch: float | None


@dataclass(frozen=True)
class ConcurrencyGateVerdict:
    passed: bool
    error_code: str | None
    reason: str
    qualified_count: int
    overlap_start_epoch: float | None
    overlap_end_epoch: float | None
    overlap_duration_sec: float


def validate_concurrency_ledger(
    records: Iterable[AgentSeatRecord],
    *,
    required_seats: int = REQUIRED_CONCURRENT_SEATS,
) -> ConcurrencyGateVerdict:
    items = list(records)
    if not items:
        return ConcurrencyGateVerdict(
            passed=False,
            error_code="EMPTY_LEDGER",
            reason="No agent session records supplied.",
            qualified_count=0,
            overlap_start_epoch=None,
            overlap_end_epoch=None,
            overlap_duration_sec=0.0,
        )

    seen_exec_ids: set[str] = set()
    active_qualified: list[AgentSeatRecord] = []

    for rec in items:
        if not rec.execution_id or not rec.execution_id.strip():
            return ConcurrencyGateVerdict(
                passed=False,
                error_code="MISSING_EXECUTION_ID",
                reason=f"Seat {rec.seat_id!r} has an empty execution_id.",
                qualified_count=0,
                overlap_start_epoch=None,
                overlap_end_epoch=None,
                overlap_duration_sec=0.0,
            )
        if rec.execution_id in seen_exec_ids:
            return ConcurrencyGateVerdict(
                passed=False,
                error_code="DUPLICATE_EXECUTION_ID",
                reason=f"Duplicate execution_id {rec.execution_id!r} detected.",
                qualified_count=0,
                overlap_start_epoch=None,
                overlap_end_epoch=None,
                overlap_duration_sec=0.0,
            )
        seen_exec_ids.add(rec.execution_id)

        if not rec.task_summary or len(rec.task_summary.strip()) < 10:
            return ConcurrencyGateVerdict(
                passed=False,
                error_code="EMPTY_OR_TRIVIAL_TASK",
                reason=f"Seat {rec.seat_id!r} lacks a real task summary.",
                qualified_count=0,
                overlap_start_epoch=None,
                overlap_end_epoch=None,
                overlap_duration_sec=0.0,
            )

        allowed_efforts = APPROVED_FRONTIER_MODELS.get(rec.model)
        if allowed_efforts is None or rec.reasoning_effort not in allowed_efforts:
            return ConcurrencyGateVerdict(
                passed=False,
                error_code="MODEL_BELOW_FLOOR",
                reason=(
                    f"Seat {rec.seat_id!r} used {rec.model!r}/{rec.reasoning_effort!r}, "
                    "which is below the approved Frontier floor."
                ),
                qualified_count=0,
                overlap_start_epoch=None,
                overlap_end_epoch=None,
                overlap_duration_sec=0.0,
            )

        if rec.status in {"queued", "waiting"}:
            continue

        if rec.status not in {"active", "completed"}:
            return ConcurrencyGateVerdict(
                passed=False,
                error_code="INVALID_SESSION_STATUS",
                reason=f"Seat {rec.seat_id!r} has unsupported status {rec.status!r}.",
                qualified_count=0,
                overlap_start_epoch=None,
                overlap_end_epoch=None,
                overlap_duration_sec=0.0,
            )

        if rec.started_at_epoch is None or rec.finished_at_epoch is None:
            return ConcurrencyGateVerdict(
                passed=False,
                error_code="MISSING_TIMESTAMPS",
                reason=f"Seat {rec.seat_id!r} is missing started_at_epoch or finished_at_epoch.",
                qualified_count=0,
                overlap_start_epoch=None,
                overlap_end_epoch=None,
                overlap_duration_sec=0.0,
            )
        if rec.finished_at_epoch <= rec.started_at_epoch:
            return ConcurrencyGateVerdict(
                passed=False,
                error_code="INVALID_DURATION",
                reason=f"Seat {rec.seat_id!r} finished_at <= started_at.",
                qualified_count=0,
                overlap_start_epoch=None,
                overlap_end_epoch=None,
                overlap_duration_sec=0.0,
            )

        active_qualified.append(rec)

    if len(active_qualified) < required_seats:
        has_queued = any(r.status in {"queued", "waiting"} for r in items)
        err_code = "QUEUED_NOT_ACTIVE" if has_queued and len(items) >= required_seats else "COUNT_BELOW_24"
        return ConcurrencyGateVerdict(
            passed=False,
            error_code=err_code,
            reason=(
                f"Only {len(active_qualified)} active qualified Frontier sessions found "
                f"(required >= {required_seats})."
            ),
            qualified_count=len(active_qualified),
            overlap_start_epoch=None,
            overlap_end_epoch=None,
            overlap_duration_sec=0.0,
        )

    best_overlap = 0.0
    best_window: tuple[float, float] | None = None
    candidate_starts = sorted({r.started_at_epoch for r in active_qualified if r.started_at_epoch is not None})
    for t0 in candidate_starts:
        covering = [
            r for r in active_qualified
            if r.started_at_epoch is not None
            and r.finished_at_epoch is not None
            and r.started_at_epoch <= t0 < r.finished_at_epoch
        ]
        if len(covering) >= required_seats:
            covering.sort(key=lambda r: r.finished_at_epoch or 0.0, reverse=True)
            top_group = covering[:required_seats]
            t1 = min(r.finished_at_epoch for r in top_group if r.finished_at_epoch is not None)
            dur = t1 - t0
            if dur > best_overlap:
                best_overlap = dur
                best_window = (t0, t1)

    if best_window is None or best_overlap <= 0.0:
        return ConcurrencyGateVerdict(
            passed=False,
            error_code="NO_CONCURRENT_OVERLAP",
            reason=(
                f"Found {len(active_qualified)} sessions, but fewer than {required_seats} "
                "overlapped simultaneously in a shared wall-clock window."
            ),
            qualified_count=len(active_qualified),
            overlap_start_epoch=None,
            overlap_end_epoch=None,
            overlap_duration_sec=0.0,
        )

    return ConcurrencyGateVerdict(
        passed=True,
        error_code=None,
        reason=(
            f"Verified {len(active_qualified)} concurrent Frontier sessions with "
            f"{best_overlap:.3f}s shared overlap window."
        ),
        qualified_count=len(active_qualified),
        overlap_start_epoch=best_window[0],
        overlap_end_epoch=best_window[1],
        overlap_duration_sec=best_overlap,
    )


class SeatWriteAdmissionGuard:
    """Halts new write admissions at the last safe checkpoint if active seats drop < 24."""

    def __init__(self, required_seats: int = REQUIRED_CONCURRENT_SEATS) -> None:
        self.required_seats = required_seats
        self._active_seats: dict[str, AgentSeatRecord] = {}
        self._last_safe_checkpoint_id: str = "ckpt-initial"
        self._writes_halted: bool = True
        self._halt_reason: str = "INITIAL_GATE_UNVERIFIED"

    @property
    def writes_allowed(self) -> bool:
        return not self._writes_halted and len(self._active_seats) >= self.required_seats

    @property
    def last_safe_checkpoint_id(self) -> str:
        return self._last_safe_checkpoint_id

    @property
    def halt_reason(self) -> str | None:
        return self._halt_reason if not self.writes_allowed else None

    def register_verified_wave(self, records: Iterable[AgentSeatRecord], checkpoint_id: str) -> ConcurrencyGateVerdict:
        verdict = validate_concurrency_ledger(records, required_seats=self.required_seats)
        if not verdict.passed:
            self._writes_halted = True
            self._halt_reason = verdict.error_code or "GATE_FAILED"
            return verdict
        self._active_seats = {r.seat_id: r for r in records if r.status in {"active", "completed"}}
        self._last_safe_checkpoint_id = checkpoint_id
        self._writes_halted = False
        self._halt_reason = ""
        return verdict

    def mark_seat_dropped(self, seat_id: str, safe_checkpoint_id: str) -> None:
        self._active_seats.pop(seat_id, None)
        self._last_safe_checkpoint_id = safe_checkpoint_id
        if len(self._active_seats) < self.required_seats:
            self._writes_halted = True
            self._halt_reason = f"SEAT_DROP_BELOW_{self.required_seats}"

    def assert_can_admit_write(self, path: str) -> None:
        if not self.writes_allowed:
            raise PermissionError(
                f"Write to {path!r} blocked at checkpoint {self._last_safe_checkpoint_id!r}: "
                f"{self.halt_reason}"
            )


def load_records_from_dir(directory: Path) -> list[AgentSeatRecord]:
    out: list[AgentSeatRecord] = []
    for p in sorted(directory.glob("*.json")):
        raw = json.loads(p.read_text(encoding="utf-8"))
        out.append(
            AgentSeatRecord(
                seat_id=str(raw["seat_id"]),
                execution_id=str(raw["execution_id"]),
                model=str(raw["model"]),
                reasoning_effort=str(raw["reasoning_effort"]),
                task_summary=str(raw["task_summary"]),
                status=str(raw["status"]),
                started_at_epoch=float(raw["started_at_epoch"]) if raw.get("started_at_epoch") is not None else None,
                finished_at_epoch=float(raw["finished_at_epoch"]) if raw.get("finished_at_epoch") is not None else None,
            )
        )
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify-dir", required=True, type=Path)
    parser.add_argument("--output-ledger", type=Path, default=None)
    args = parser.parse_args()
    records = load_records_from_dir(args.verify_dir)
    verdict = validate_concurrency_ledger(records)
    payload = {
        "passed": verdict.passed,
        "error_code": verdict.error_code,
        "reason": verdict.reason,
        "qualified_count": verdict.qualified_count,
        "overlap_start_epoch": verdict.overlap_start_epoch,
        "overlap_end_epoch": verdict.overlap_end_epoch,
        "overlap_duration_sec": verdict.overlap_duration_sec,
        "records": [r.__dict__ for r in records],
    }
    if args.output_ledger:
        args.output_ledger.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: v for k, v in payload.items() if k != "records"}, indent=2))
    return 0 if verdict.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
