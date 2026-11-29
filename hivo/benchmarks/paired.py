"""Provider-independent scheduling and accounting for paired benchmark arms.

The evaluator owns execution, isolation, budget enforcement and independent
grading. This module compares declared budgets and observed verdicts only;
it does not certify budget compliance or draw conclusions beyond the cohort.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from hashlib import sha256
from itertools import combinations, groupby
from random import Random
from typing import Any, Literal

from .manifest import BenchmarkBudgets, BenchmarkManifest, BenchmarkRole

PairedStatus = Literal["pass", "fail", "blocked", "unstarted"]
_STATUSES: tuple[PairedStatus, ...] = ("pass", "fail", "blocked", "unstarted")


@dataclass(frozen=True, slots=True)
class PairedAttempt:
    """One arm of a matched case/trial, with no arm-specific budget overrides."""

    case_id: str
    arm: str
    trial: int
    seed: int
    budgets: BenchmarkBudgets


@dataclass(frozen=True, slots=True)
class PairedAttemptResult:
    attempt: PairedAttempt
    status: PairedStatus
    error_type: str | None = None


@dataclass(frozen=True, slots=True)
class PairedCohortReport:
    manifest: BenchmarkManifest
    role: BenchmarkRole
    case_ids: tuple[str, ...]
    arms: tuple[str, ...]
    trials: int
    attempts: tuple[PairedAttemptResult, ...]
    interrupted: bool

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-ready meta, summary and cases in frozen cohort order."""
        arm_counts: dict[str, Counter[PairedStatus]] = {arm: Counter() for arm in self.arms}
        pair_counts: dict[tuple[str, str], Counter[tuple[PairedStatus, PairedStatus]]] = {
            pair: Counter() for pair in combinations(self.arms, 2)
        }
        cases = []
        for case_id, case_rows in groupby(self.attempts, key=lambda row: row.attempt.case_id):
            trial_records = []
            for trial, trial_rows in groupby(case_rows, key=lambda row: row.attempt.trial):
                matched = tuple(trial_rows)
                by_arm = {row.attempt.arm: row.status for row in matched}
                for arm, status in by_arm.items():
                    arm_counts[arm][status] += 1
                for (left, right), counts in pair_counts.items():
                    counts[by_arm[left], by_arm[right]] += 1
                trial_records.append({
                    "trial": trial,
                    "seed": matched[0].attempt.seed,
                    "attempts": [
                        {"arm": row.attempt.arm, "status": row.status, "error_type": row.error_type}
                        for row in matched
                    ],
                })
            cases.append({"task_id": case_id, "trials": trial_records})

        planned_n = len(self.case_ids) * self.trials
        pairs = []
        for (left, right), counts in pair_counts.items():
            grades = {
                "both_pass_n": counts["pass", "pass"],
                "left_pass_right_fail_n": counts["pass", "fail"],
                "left_fail_right_pass_n": counts["fail", "pass"],
                "both_fail_n": counts["fail", "fail"],
            }
            pairs.append({
                "left_arm": left,
                "right_arm": right,
                "planned_n": planned_n,
                **grades,
                "incomplete_n": planned_n - sum(grades.values()),
                "status_counts": {
                    a: {b: counts[a, b] for b in _STATUSES} for a in _STATUSES
                },
            })

        return {
            "meta": {
                "dataset": self.manifest.dataset,
                "dataset_revision": self.manifest.dataset_revision,
                "manifest_sha256": self.manifest.sha256,
                "slice_role": self.role,
                **asdict(self.manifest.provenance),
                "budgets": asdict(self.manifest.budgets),
                "planned_instance_ids": list(self.case_ids),
                "arms": list(self.arms),
                "trials_per_case": self.trials,
            },
            "summary": {
                "planned_case_n": len(self.case_ids),
                "planned_match_n": planned_n,
                "planned_attempt_n": planned_n * len(self.arms),
                "interrupted": self.interrupted,
                "arms": {
                    arm: {
                        "planned_n": planned_n,
                        "counts": {status: counts[status] for status in _STATUSES},
                        "pass_rate": counts["pass"] / planned_n if planned_n else None,
                    }
                    for arm, counts in arm_counts.items()
                },
                "pairs": pairs,
                "interpretation": (
                    "Descriptive for this cohort only; repeated trials are not independent cases. "
                    "No general superiority is inferred."
                ),
            },
            "cases": cases,
        }


def _arm_order(arms: Sequence[str], base_row: tuple[int, ...], index: int) -> tuple[str, ...]:
    # A balanced Latin square equalizes positions per n rows; odd squares
    # need the reversed rows as well to equalize pairwise precedence.
    n = len(arms)
    block, shift = divmod(index, n)
    if n % 2 == 0:
        shift = shift // 2 + (shift % 2) * (n // 2)
    order = tuple(arms[(offset + shift) % n] for offset in base_row)
    return order[::-1] if n % 2 and block % 2 else order


def run_paired_cohort(
    manifest: BenchmarkManifest,
    role: BenchmarkRole,
    arms: Sequence[str],
    evaluate: Callable[[PairedAttempt], PairedStatus],
    *,
    trials: int = 1,
) -> PairedCohortReport:
    """Dispatch a frozen split in manifest order, with 1-based trials per case.

    Each case/trial shares a derived seed and the exact manifest budgets across
    all arms. The manifest seed shuffles arm labels before counterbalancing.
    Use a validated manifest and return ``pass`` only for independently verified
    success. Exceptions and invalid verdicts are blocked, with no retry or raw
    exception message. A callback ``KeyboardInterrupt`` also stops dispatch,
    retaining every remaining slot as ``unstarted``.
    """
    if type(trials) is not int or trials < 1:
        raise ValueError("trials must be a positive integer")
    if isinstance(arms, (str, bytes, bytearray)) or not isinstance(arms, Sequence):
        raise ValueError("arms must be an ordered sequence of labels")
    names = tuple(arms)
    if any(
        type(name) is not str or not name or not name.isprintable() or name != name.strip()
        for name in names
    ):
        raise ValueError("arm labels must be nonempty printable strings without surrounding whitespace")
    if len(names) < 2 or len(set(names)) != len(names):
        raise ValueError("arms must contain at least two unique labels")
    if not callable(evaluate):
        raise TypeError("evaluate must be a callable")

    case_ids = manifest.ids_for(role)
    budgets = manifest.budgets
    seed = manifest.provenance.seed
    shuffled = list(names)
    Random(seed).shuffle(shuffled)
    base_row = tuple((i + 1) // 2 if i % 2 else -(i // 2) for i in range(len(names)))
    results: list[PairedAttemptResult] = []
    interrupted = False

    for case_index, case_id in enumerate(case_ids):
        for trial in range(1, trials + 1):
            material = f"{seed}\0{case_id}\0{trial}".encode("utf-8")
            match_seed = int.from_bytes(sha256(material).digest()[:4], "big") >> 1
            order = _arm_order(shuffled, base_row, case_index * trials + trial - 1)
            for arm in order:
                attempt = PairedAttempt(case_id, arm, trial, match_seed, budgets)
                if interrupted:
                    result = PairedAttemptResult(attempt, "unstarted")
                else:
                    try:
                        status = evaluate(attempt)
                    except KeyboardInterrupt:
                        interrupted = True
                        result = PairedAttemptResult(attempt, "blocked", "KeyboardInterrupt")
                    except Exception as exc:
                        result = PairedAttemptResult(attempt, "blocked", type(exc).__name__)
                    else:
                        if type(status) is not str or status not in _STATUSES:
                            result = PairedAttemptResult(attempt, "blocked", "InvalidOutcome")
                        else:
                            result = PairedAttemptResult(attempt, status)
                results.append(result)

    return PairedCohortReport(manifest, role, case_ids, names, trials, tuple(results), interrupted)
