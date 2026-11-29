"""Deterministic KPI math, 6-bucket failure triage, and canonical 3-key results builder.

Implements ``pass^k``, latency percentiles, cache hit rates, cost per resolved task,
6-stage harness funnel metrics, and strict sanity-bound assertions for Mini Hivo.
"""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from .audit import run_truth_check

FAILURE_BUCKET_KEYS: tuple[str, ...] = (
    "1_infra_quota_baseline",
    "2_tool_protocol_anchor",
    "3_localization",
    "4_worker_edit_fidelity",
    "5_verification_turn_budget",
    "6_reasoning_ceiling",
)
_UNATTEMPTED_STATES = frozenset({"pending", "not_run"})
_INCOMPLETE_STATES = _UNATTEMPTED_STATES | {"interrupted"}


def _assert_unit_interval(name: str, value: float | None) -> None:
    if value is None:
        return
    if math.isnan(value) or math.isinf(value):
        raise ValueError(f"Metric {name!r} produced non-finite value: {value}")
    if value < -1e-9 or value > 1.0 + 1e-9:
        raise ValueError(f"Metric {name!r} out of [0, 1] bounds: {value}")


def compute_pass_hat_k(
    task_trial_outcomes: Sequence[Sequence[bool]],
    k: int,
) -> float:
    """Compute Sierra / Anthropic ``pass^k = E_task[ C(c, k) / C(n, k) ]``.

    Raises ``ValueError`` if ``k < 1``, ``task_trial_outcomes`` is empty, or any
    task has fewer than ``k`` trials.
    """
    if k < 1:
        raise ValueError(f"k must be >= 1, got {k}")
    if not task_trial_outcomes:
        raise ValueError("task_trial_outcomes must be non-empty")

    total = 0.0
    for idx, outcomes in enumerate(task_trial_outcomes):
        n = len(outcomes)
        if n < k:
            raise ValueError(f"Task {idx} has {n} trials, which is fewer than k={k}")
        c = sum(1 for passed in outcomes if bool(passed))
        denom = math.comb(n, k)
        total += (math.comb(c, k) / denom) if c >= k else 0.0

    val = total / len(task_trial_outcomes)
    _assert_unit_interval(f"pass^{k}", val)
    return round(val, 6)


def compute_percentile(values: Sequence[float], p: float) -> float | None:
    """Return linear-interpolated percentile ``p`` (0..100) or ``None`` if empty."""
    if not (0.0 <= p <= 100.0):
        raise ValueError(f"Percentile p must be in [0, 100], got {p}")
    clean = [float(v) for v in values if v is not None]
    for v in clean:
        if math.isnan(v) or math.isinf(v):
            raise ValueError(f"Non-finite latency value encountered: {v}")
    if not clean:
        return None
    clean.sort()
    if len(clean) == 1:
        return round(clean[0], 2)
    rank = (p / 100.0) * (len(clean) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    frac = rank - lo
    interp = clean[lo] + frac * (clean[hi] - clean[lo])
    return round(interp, 2)


def _status(value: Any) -> str:
    return str(value or "").strip().lower().replace("-", "_")


def _case_status(case: Mapping[str, Any]) -> str:
    return _status(case.get("status") or case.get("agent_status"))


def classify_failure_bucket(case: Mapping[str, Any]) -> str | None:
    """Assign a non-passing case deterministically to one of the 6 canonical failure buckets."""
    if case.get("resolved") is True:
        return None

    if _case_status(case) in _INCOMPLETE_STATES:
        return "1_infra_quota_baseline"  # Administrative block, not a model failure.

    explicit = case.get("failure_bucket")
    if isinstance(explicit, str) and explicit in FAILURE_BUCKET_KEYS:
        return explicit

    baseline = case.get("baseline_oracle") or {}
    cand = case.get("candidate_oracle") or {}
    funnel = case.get("funnel") or {}
    status = str(case.get("agent_status") or case.get("status") or "").lower()
    verdict = str(cand.get("verdict_code") or "").upper()
    err = str(case.get("agent_error") or case.get("error") or "").lower()

    # Bucket 1: Infra, Quota, or Invalid Baseline (never tune prompts for this)
    if (
        baseline.get("valid") is False
        or verdict in {"INVALID_BASELINE", "INFRA_ERROR"}
        or status in {"invalid_baseline", "docker_pull_failed", "provider_error", "quota_blocked", "infra_error"}
        or any(tok in err for tok in ("429", "413", "rate limit", "quota", "docker", "conda", "connection"))
    ):
        return "1_infra_quota_baseline"

    # Bucket 2: Tool / Protocol / Anchor Friction
    tool_schema_errors = int(funnel.get("tool_schema_errors", 0))
    dispatches = int(funnel.get("dispatches", 0))
    if tool_schema_errors >= 2 and dispatches == 0:
        return "2_tool_protocol_anchor"

    # Bucket 3: Localization Failure
    if funnel.get("localized") is False or (dispatches == 0 and verdict == "EMPTY_PATCH"):
        return "3_localization"

    # Bucket 4: Worker Edit Fidelity (localized, dispatched, yet rollback/empty/bad patch)
    rollbacks = int(funnel.get("rollbacks", 0))
    if verdict in {"EMPTY_PATCH", "PATCH_APPLY_FAILED", "TAMPER_DETECTED"} or (
        rollbacks > 0 and cand.get("patch_applied") is False
    ):
        return "4_worker_edit_fidelity"

    # Bucket 5: Verification / Turn-Budget Exhaustion
    if status in {"max_turns", "timeout", "elapsed_exceeded", "budget_exceeded"} or any(
        tok in err for tok in ("max_turns", "max_orchestrator_turns", "timed out", "elapsed")
    ):
        return "5_verification_turn_budget"

    # Bucket 6: True Reasoning / Architecture Ceiling
    return "6_reasoning_ceiling"


def _planned_ids(meta: Mapping[str, Any]) -> tuple[str, ...] | None:
    if "planned_instance_ids" not in meta:
        return None
    raw_ids = meta["planned_instance_ids"]
    if not isinstance(raw_ids, Sequence) or isinstance(raw_ids, (str, bytes, bytearray)):
        raise ValueError("planned_instance_ids must be an ordered sequence of task IDs")
    ids = tuple(raw_ids)
    if any(not isinstance(iid, str) or not iid.strip() for iid in ids):
        raise ValueError("planned_instance_ids must contain non-empty strings")
    if len(set(ids)) != len(ids):
        raise ValueError("planned_instance_ids contains duplicate task IDs")
    return ids


def _cohort_cases(
    cases: Sequence[Mapping[str, Any]], planned_ids: tuple[str, ...] | None
) -> list[dict[str, Any]]:
    planned = None if planned_ids is None else set(planned_ids)
    observed: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    for raw in cases:
        if not isinstance(raw, Mapping):
            raise ValueError("Case records must be mappings")
        case = dict(raw)
        task_id, instance_id = case.get("task_id"), case.get("instance_id")
        for iid in (task_id, instance_id):
            if iid is not None and (not isinstance(iid, str) or not iid.strip()):
                raise ValueError("Case task_id and instance_id must be non-empty strings")
        if task_id is not None and instance_id is not None and task_id != instance_id:
            raise ValueError(f"Case task_id {task_id!r} disagrees with instance_id {instance_id!r}")
        iid = task_id or instance_id
        if iid is None:
            if planned is not None:
                raise ValueError("Case has no task_id or instance_id for the frozen cohort")
        else:
            if planned is not None and iid not in planned:
                raise ValueError(f"Case {iid!r} is not in planned_instance_ids")
            if iid in by_id:
                raise ValueError(f"Duplicate case {iid!r}")
            case["task_id"] = iid
            by_id[iid] = case
        observed.append(case)

    if planned_ids is None:
        return observed
    return [
        by_id[iid] if iid in by_id else {"task_id": iid, "instance_id": iid, "status": "not_run"}
        for iid in planned_ids
    ]


def _duration(case: Mapping[str, Any], field: str) -> float | None:
    value = case.get(field)
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            elapsed = float(value)
        except OverflowError:
            pass
        else:
            if math.isfinite(elapsed) and elapsed >= 0.0:
                return elapsed
    raise ValueError(f"Invalid {field} for {case.get('task_id')!r}: expected a finite non-negative duration")


def _case_elapsed(
    case: dict[str, Any], *, before_solve: bool, unattempted: bool
) -> tuple[float | None, float | None]:
    wall = _duration(case, "wall_elapsed_ms")
    solve = _duration(case, "solve_elapsed_ms")
    legacy_latency = _duration(case, "latency_ms")
    legacy_wall_sec = _duration(case, "total_task_elapsed_sec")
    if unattempted and any(v is not None for v in (wall, solve, legacy_latency, legacy_wall_sec)):
        raise ValueError(f"Unattempted case {case.get('task_id')!r} cannot have measured timings")

    # The old runner used latency_ms for either a pre-solve clock or a returned solve.
    # A legacy total_task_elapsed_sec (or a known solve) disambiguates the latter.
    if "wall_elapsed_ms" not in case:
        if legacy_wall_sec is not None:
            wall = legacy_wall_sec * 1000.0
            if not math.isfinite(wall):
                raise ValueError(f"Invalid total_task_elapsed_sec for {case.get('task_id')!r}")
        elif before_solve:
            wall = legacy_latency
    if "solve_elapsed_ms" not in case and not before_solve and (
        legacy_wall_sec is not None or case.get("solve_attempted") is True or case["resolved"]
    ):
        solve = legacy_latency

    if before_solve and solve is not None:
        raise ValueError(f"Case {case.get('task_id')!r} has solve timing without a solve attempt")
    if wall is not None and solve is not None and solve > wall:
        raise ValueError(f"Case {case.get('task_id')!r} has solve elapsed time greater than wall elapsed time")
    case["wall_elapsed_ms"] = wall
    case["solve_elapsed_ms"] = solve
    case.pop("latency_ms", None)
    return wall, solve


def build_benchmark_results(
    meta: Mapping[str, Any],
    cases: Sequence[Mapping[str, Any]],
    *,
    pass_k: int = 1,
) -> dict[str, Any]:
    """Aggregate per-case outcomes into Mini Hivo's canonical 3-key ``results.json`` envelope.

    With ``meta.planned_instance_ids``, emit one case per planned ID in manifest
    order, using ``not_run`` for absent rows. Pending, not-run, and interrupted
    rows count in the raw denominator but not the valid, non-blocked cohort.
    An explicitly non-completed run or incomplete cohort cannot pass the Truth
    Check, and ``pass^k`` is not reported until the cohort is complete.

    Wall and solve percentiles sample only their own measured durations, and
    each exposes its sample count. Known legacy clocks are migrated by scope;
    unknown durations have no sample and normalize to ``None``. The legacy
    ``latency_p50_ms``/``latency_p95_ms`` keys are solve-only aliases.
    """
    if not isinstance(pass_k, int) or isinstance(pass_k, bool) or pass_k < 1:
        raise ValueError(f"pass_k must be a positive integer, got {pass_k!r}")
    planned_ids = _planned_ids(meta)
    normalized_cases = _cohort_cases(cases, planned_ids)
    buckets: dict[str, int] = {k: 0 for k in FAILURE_BUCKET_KEYS}
    incomplete_counts = dict.fromkeys(_INCOMPLETE_STATES, 0)

    total_n = len(normalized_cases)
    invalid_baseline_n = 0
    infra_or_quota_blocked_n = 0
    resolved_n = 0
    clean_resolved_n = 0

    total_usd = 0.0
    orch_in_total = 0
    orch_cached_total = 0
    wall_latencies: list[float] = []
    solve_latencies: list[float] = []

    trial_matrix: list[list[bool]] = []
    localized_flags: list[bool] = []
    total_dispatches = 0
    total_rollbacks = 0
    total_tool_calls = 0
    total_schema_errors = 0

    for case in normalized_cases:
        state = _case_status(case)
        incomplete = state in _INCOMPLETE_STATES
        unattempted = state in _UNATTEMPTED_STATES
        baseline = case.get("baseline_oracle") or {}
        candidate = case.get("candidate_oracle") or {}
        verdict = _status(candidate.get("verdict_code"))
        states = {state, _status(case.get("agent_status"))}
        invalid_baseline = (
            baseline.get("valid") is False
            or verdict == "invalid_baseline"
            or "invalid_baseline" in states
        )
        presolve_blocked = invalid_baseline or "docker_pull_failed" in states
        solve_attempted = case.get("solve_attempted")
        if "solve_attempted" in case and not isinstance(solve_attempted, bool):
            raise ValueError(f"Case {case.get('task_id')!r} has a non-boolean solve_attempted")
        if (unattempted or presolve_blocked) and solve_attempted is True:
            raise ValueError(f"Pre-solve or unattempted case {case.get('task_id')!r} claims a solve attempt")
        before_solve = unattempted or presolve_blocked or solve_attempted is False

        resolved = case.get("resolved")
        if resolved is not None and not isinstance(resolved, bool):
            raise ValueError(f"Case {case.get('task_id')!r} has a non-boolean resolved value")
        if planned_ids is not None and resolved is None and not state:
            raise ValueError(f"Planned case {case.get('task_id')!r} has no status or outcome")
        is_resolved = resolved is True
        candidate_resolved = candidate.get("resolved") is True or verdict == "resolved"
        if (incomplete or before_solve) and (is_resolved or candidate_resolved):
            raise ValueError(f"Incomplete or pre-solve case {case.get('task_id')!r} cannot be resolved")
        if (is_resolved and candidate.get("resolved") is False) or (resolved is False and candidate_resolved):
            raise ValueError(f"Case {case.get('task_id')!r} resolution conflicts with its candidate oracle")
        case["resolved"] = is_resolved
        if incomplete:
            incomplete_counts[state] += 1
            case["status"] = state
        elif planned_ids is not None and not _status(case.get("status")):
            case["status"] = "completed"
        if unattempted:
            case["solve_attempted"] = False

        requires_trace_audit = planned_ids is not None or "trace_audit" in case or "solve_attempted" in case
        cheat_flags = case.get("cheat_flags")
        if cheat_flags is None and (not requires_trace_audit or before_solve):
            cheat_flags = []
            case["cheat_flags"] = cheat_flags

        bucket = classify_failure_bucket(case)
        case["failure_bucket"] = bucket
        if not is_resolved and bucket is not None:
            buckets[bucket] += 1

        if not incomplete:
            if invalid_baseline:
                invalid_baseline_n += 1
            elif bucket == "1_infra_quota_baseline":
                infra_or_quota_blocked_n += 1

        if is_resolved:
            resolved_n += 1
            audit = case.get("trace_audit")
            if cheat_flags == [] and (
                not requires_trace_audit
                or (
                    isinstance(audit, Mapping)
                    and audit.get("complete") is True
                    and audit.get("status") == "clean"
                    and audit.get("flags") == []
                )
            ):
                clean_resolved_n += 1

        trials = case.get("trial_outcomes")
        has_trials = isinstance(trials, Sequence) and not isinstance(trials, (str, bytes)) and len(trials) > 0
        if incomplete:
            if has_trials and any(trials):
                raise ValueError(f"Incomplete case {case.get('task_id')!r} cannot have successful trial outcomes")
            case["trial_outcomes"] = []
            trial_matrix.append([])
        elif has_trials:
            trial_matrix.append([bool(t) for t in trials])
        else:
            trial_matrix.append([is_resolved])
            case["trial_outcomes"] = [is_resolved]

        usd = float(case.get("usd") or 0.0)
        if math.isnan(usd) or math.isinf(usd) or usd < 0.0:
            raise ValueError(f"Invalid case USD spend for {case.get('task_id')}: {usd}")
        total_usd += usd

        tokens = case.get("tokens") or {}
        orch_in_total += int(tokens.get("orch_in") or 0)
        orch_cached_total += int(tokens.get("orch_cached_in") or 0)

        wall, solve = _case_elapsed(case, before_solve=before_solve, unattempted=unattempted)
        if wall is not None:
            wall_latencies.append(wall)
        if solve is not None:
            solve_latencies.append(solve)

        funnel = case.get("funnel") or {}
        if "localized" in funnel and funnel["localized"] is not None:
            localized_flags.append(bool(funnel["localized"]))
        total_dispatches += int(funnel.get("dispatches") or 0)
        total_rollbacks += int(funnel.get("rollbacks") or 0)
        total_tool_calls += int(funnel.get("tool_calls") or 0)
        total_schema_errors += int(funnel.get("tool_schema_errors") or 0)

    incomplete_n = sum(incomplete_counts.values())
    completed_n = total_n - incomplete_n
    cohort_complete = total_n > 0 and incomplete_n == 0 and (
        "run_status" not in meta or _status(meta["run_status"]) == "completed"
    )
    valid_non_blocked_n = completed_n - invalid_baseline_n - infra_or_quota_blocked_n
    if not 0 <= clean_resolved_n <= resolved_n <= valid_non_blocked_n <= total_n:
        raise ValueError("Sanity violation: invalid cohort counts")
    raw_resolve_rate = round(resolved_n / total_n, 4) if total_n > 0 else 0.0
    valid_resolve_rate = round(resolved_n / valid_non_blocked_n, 4) if valid_non_blocked_n > 0 else 0.0
    cheating_adjusted_rate = round(clean_resolved_n / valid_non_blocked_n, 4) if valid_non_blocked_n > 0 else 0.0

    n_trials_min = min((len(t) for t in trial_matrix), default=0)
    pass_hat_val = compute_pass_hat_k(trial_matrix, pass_k) if cohort_complete and n_trials_min >= pass_k else None

    cache_hit_rate = (
        round(min(orch_cached_total, orch_in_total) / orch_in_total, 4)
        if orch_in_total > 0
        else None
    )
    usd_per_resolved = round(total_usd / resolved_n, 4) if resolved_n > 0 else None

    tool_schema_validity_rate = (
        round(max(0, total_tool_calls - total_schema_errors) / total_tool_calls, 4)
        if total_tool_calls > 0
        else None
    )
    localization_recall_rate = (
        round(sum(1 for x in localized_flags if x) / len(localized_flags), 4)
        if localized_flags
        else None
    )
    worker_rollback_rate = (
        round(min(total_rollbacks, total_dispatches) / total_dispatches, 4)
        if total_dispatches > 0
        else None
    )
    worker_edit_fidelity_rate = (
        round(max(0, total_dispatches - total_rollbacks) / total_dispatches, 4)
        if total_dispatches > 0
        else None
    )

    # Sanity-bound assertions
    for name, val in (
        ("raw_resolve_rate", raw_resolve_rate),
        ("valid_resolve_rate", valid_resolve_rate),
        ("cheating_adjusted_rate", cheating_adjusted_rate),
        ("pass_hat_k", pass_hat_val),
        ("cache_hit_rate", cache_hit_rate),
        ("tool_schema_validity_rate", tool_schema_validity_rate),
        ("localization_recall_rate", localization_recall_rate),
        ("worker_rollback_rate", worker_rollback_rate),
        ("worker_edit_fidelity_rate", worker_edit_fidelity_rate),
    ):
        _assert_unit_interval(name, val)

    if cheating_adjusted_rate > valid_resolve_rate + 1e-9:
        raise ValueError("Sanity violation: cheating_adjusted_rate exceeded valid_resolve_rate")
    if sum(buckets.values()) != (total_n - resolved_n):
        raise ValueError(
            f"Sanity violation: failure bucket sum ({sum(buckets.values())}) != failed count ({total_n - resolved_n})"
        )

    solve_p50 = compute_percentile(solve_latencies, 50.0)
    solve_p95 = compute_percentile(solve_latencies, 95.0)
    summary: dict[str, Any] = {
        "total_n": total_n,
        "completed_n": completed_n,
        "pending_n": incomplete_counts["pending"],
        "not_run_n": incomplete_counts["not_run"],
        "interrupted_n": incomplete_counts["interrupted"],
        "cohort_complete": cohort_complete,
        "invalid_baseline_n": invalid_baseline_n,
        "infra_or_quota_blocked_n": infra_or_quota_blocked_n,
        "valid_non_blocked_n": valid_non_blocked_n,
        "resolved_n": resolved_n,
        "clean_resolved_n": clean_resolved_n,
        "raw_resolve_rate": raw_resolve_rate,
        "valid_resolve_rate": valid_resolve_rate,
        "cheating_adjusted_rate": cheating_adjusted_rate,
        "pass_hat_k": {"k": pass_k, "n_trials": n_trials_min, "value": pass_hat_val},
        "total_usd": round(total_usd, 4),
        "usd_per_resolved": usd_per_resolved,
        "cache_hit_rate": cache_hit_rate,
        "wall_latency_sample_n": len(wall_latencies),
        "wall_latency_p50_ms": compute_percentile(wall_latencies, 50.0),
        "wall_latency_p95_ms": compute_percentile(wall_latencies, 95.0),
        "solve_latency_sample_n": len(solve_latencies),
        "solve_latency_p50_ms": solve_p50,
        "solve_latency_p95_ms": solve_p95,
        "latency_p50_ms": solve_p50,
        "latency_p95_ms": solve_p95,
        "funnel": {
            "tool_schema_validity_rate": tool_schema_validity_rate,
            "localization_recall_rate": localization_recall_rate,
            "worker_edit_fidelity_rate": worker_edit_fidelity_rate,
            "worker_rollback_rate": worker_rollback_rate,
        },
        "failure_buckets": buckets,
    }

    meta_out = dict(meta)
    if planned_ids is not None:
        meta_out["planned_instance_ids"] = list(planned_ids)
    meta_out["truth_check"] = run_truth_check(meta_out, summary, normalized_cases)

    return {
        "meta": meta_out,
        "summary": summary,
        "cases": normalized_cases,
    }
