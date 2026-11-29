"""Local worker dev evidence, assembled without starting a model or a probe."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from math import isfinite
import re
from statistics import mean
from typing import Any, Literal

from hivo.providers.types import MAX_LOCAL_WORKER_CTX

from .preflight import _canonical_model_name, _digest, _quantization

ProbeStatus = Literal["passed", "failed", "fixture_error", "host_error", "not_run"]
_PROBE_STATUSES = ("passed", "failed", "fixture_error", "host_error", "not_run")
_COMPARABLE = ("verified", "dependent_replay_failure", "output_artifact_failure")
_FOUR_GIB_MIB = 4 * 1024
_GIT_SHA = re.compile(r"[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?")


def _availability(report: Mapping[str, Any]) -> dict[str, Any]:
    worker = report.get("local_worker")
    if not isinstance(worker, Mapping):
        worker = {}
    row = {field: worker.get(field) for field in (
        "model", "pulled", "loaded", "requested_digest", "pulled_digest", "loaded_digest",
        "requested_context", "loaded_context", "quantization_level", "gpu_residency_pct",
    )}
    row.update(
        requested_model=report.get("worker_model"),
        status=worker.get("status", "not_checked"),
        failed_required=list(report.get("failed_required", ())),
    )
    digest = _digest(row["loaded_digest"])
    context = row["requested_context"]
    row["ready"] = (
        report.get("ready") is True
        and not row["failed_required"]
        and row["status"] == "ready"
        and row["pulled"] is True and row["loaded"] is True
        and row["model"] is not None and row["model"] == _canonical_model_name(row["requested_model"])
        and digest is not None and digest == row["pulled_digest"]
        and row["requested_digest"] in (None, digest)
        and type(context) is int and 512 <= context <= MAX_LOCAL_WORKER_CTX and context == row["loaded_context"]
        and _quantization({"details": row}) is not None
        and row["gpu_residency_pct"] == 100.0
    )
    return row


def worker_availability_matrix(preflights: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Project ``run_preflight`` receipts, including absent tags and unknown fields."""
    return [_availability(report) for report in preflights]


def compare_artifact_bytes(*, expected: bytes | None, observed: bytes | None) -> ProbeStatus:
    """Compare independently collected bytes; ``observed=None`` means no artifact."""
    if not isinstance(expected, bytes) or (observed is not None and not isinstance(observed, bytes)):
        return "fixture_error"
    return "passed" if observed == expected else "failed"


def _classify(availability: Mapping[str, Any], replay: ProbeStatus, artifact: ProbeStatus) -> str:
    if availability["status"] == "absent":
        return "host_missing_model"
    if availability["status"] == "cpu_spill":
        return "host_cpu_spill"
    if not availability["ready"]:
        return "host_blocked"
    if "fixture_error" in (replay, artifact):
        return "fixture_failure"
    if "host_error" in (replay, artifact):
        return "host_probe_error"
    if replay == "failed":
        return "dependent_replay_failure"
    if artifact == "failed":
        return "output_artifact_failure"
    return "verified" if replay == artifact == "passed" else "not_measured"


def _four_gib_status(gpu_total_mib: int | None, status: str) -> str:
    if gpu_total_mib is not None and (type(gpu_total_mib) is not int or gpu_total_mib <= 0):
        raise ValueError("gpu_total_mib must be a positive integer or None")
    return status if gpu_total_mib == _FOUR_GIB_MIB else "not_measured"


def qualify_worker(
    preflight_report: Mapping[str, Any],
    *,
    dependent_replay: ProbeStatus = "not_run",
    output_artifact: ProbeStatus = "not_run",
    think: bool | None = None,
    gpu_total_mib: int | None = None,
) -> dict[str, Any]:
    """Classify a preflight and independent checks of the same requested worker.

    The caller records exact dependent reads and a validated terminal reply, and
    grades persisted output independently. A broken checker or unavailable
    fixture is ``fixture_error``; failed transport is ``host_error``. Neither
    counts as a model capability failure. No recorded probe can override a
    blocked preflight. GPU capacity is independently measured total memory of
    the GPU used in this run, not the model's allocated bytes or free VRAM.
    """
    if dependent_replay not in _PROBE_STATUSES or output_artifact not in _PROBE_STATUSES:
        raise ValueError("Invalid probe status")
    if think is not None and type(think) is not bool:
        raise ValueError("think must be a bool or None")

    availability = _availability(preflight_report)
    status = _classify(availability, dependent_replay, output_artifact)
    return {
        "status": status, "availability": availability, "think": think, "gpu_total_mib": gpu_total_mib,
        "checks": {"dependent_replay": dependent_replay, "output_artifact": output_artifact},
        "four_gib_status": _four_gib_status(gpu_total_mib, status),
    }


@dataclass(frozen=True)
class DevWorkerConfig:
    """Recorded condition; protocol SHA pins the shared cases, tooling and bounds."""

    harness_sha: str
    protocol_sha256: str
    host_id: str
    model: str
    model_digest: str
    quantization: str
    context: int
    think: bool
    slice_role: Literal["dev"]
    source_sha256: str | None = None  # Exact harness fingerprint when the tested tree was dirty.
    route: str = "worker_qualification"


@dataclass(frozen=True)
class DevMeasurement:
    qualification: Mapping[str, Any]
    elapsed_ms: float | None = None
    output_tokens: int | None = None


_VARIABLE_FIELDS = {
    "context": {"context"},
    "think": {"think"},
    "model": {"model", "model_digest", "quantization"},
    "harness": {"harness_sha", "source_sha256"},
    "route": {"route"},
}


def _provenance(config: DevWorkerConfig) -> dict[str, Any]:
    record = asdict(config)
    sha = config.harness_sha
    if not isinstance(sha, str) or not _GIT_SHA.fullmatch(sha):
        raise ValueError("harness_sha must be a full Git object ID")
    record["harness_sha"] = sha.lower()
    for field in ("protocol_sha256", "model_digest", "source_sha256"):
        if field == "source_sha256" and record[field] is None:
            continue
        digest = _digest(record[field])
        if digest is None:
            raise ValueError(f"{field} must be a full SHA-256 digest")
        record[field] = digest
    if config.slice_role != "dev":
        raise ValueError("Only dev-slice records can be paired")
    if type(config.context) is not int or not 512 <= config.context <= MAX_LOCAL_WORKER_CTX:
        raise ValueError("context must be within the local worker limit")
    if type(config.think) is not bool:
        raise ValueError("think must be a bool")
    for field in ("host_id", "route"):
        if not isinstance(record[field], str) or not record[field].strip():
            raise ValueError(f"{field} must name the recorded condition")
    record["model"] = _canonical_model_name(config.model)
    record["quantization"] = _quantization({"details": {"quantization_level": config.quantization}})
    if record["model"] is None or record["quantization"] is None:
        raise ValueError("An exact model tag and quantization are required")
    return record


def _measurement(case: DevMeasurement, config: Mapping[str, Any]) -> dict[str, Any]:
    q = case.qualification
    available = q["availability"]
    checks = q["checks"]
    replay, artifact = checks["dependent_replay"], checks["output_artifact"]
    status = _classify(available, replay, artifact)
    if replay not in _PROBE_STATUSES or artifact not in _PROBE_STATUSES or q["status"] != status:
        raise ValueError("Qualification status disagrees with host or probe evidence")
    for field, expected in (
        ("model", config["model"]), ("requested_context", config["context"]),
        ("requested_digest", config["model_digest"]),
    ):
        if available[field] is not None and available[field] != expected:
            raise ValueError(f"Recorded {field} disagrees with arm configuration")
    if available["ready"] and (
        available["loaded_digest"] != config["model_digest"]
        or available["loaded_context"] != config["context"]
        or available["quantization_level"] != config["quantization"]
        or q["think"] is not config["think"]
    ):
        raise ValueError("Loaded digest, context, quantization or think disagrees with arm configuration")
    elapsed = case.elapsed_ms
    if elapsed is not None:
        try:
            valid = type(elapsed) in (int, float) and isfinite(elapsed) and elapsed >= 0
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError("elapsed_ms must be finite and non-negative")
    tokens = case.output_tokens
    if tokens is not None and (type(tokens) is not int or tokens < 0):
        raise ValueError("output_tokens must be a non-negative integer")
    gpu_total = q["gpu_total_mib"]
    return {
        "status": status, "elapsed_ms": elapsed, "output_tokens": tokens,
        "preflight_status": available["status"], "gpu_total_mib": gpu_total,
        "four_gib_status": _four_gib_status(gpu_total, status),
    }


def _delta(left: Mapping[str, Any], right: Mapping[str, Any], field: str) -> float | int | None:
    if left[field] is None or right[field] is None:
        return None
    return right[field] - left[field]


def aggregate_paired_dev(
    control: DevWorkerConfig,
    variant: DevWorkerConfig,
    control_cases: Mapping[str, DevMeasurement],
    variant_cases: Mapping[str, DevMeasurement],
    *,
    vary: Literal["context", "think", "model", "harness", "route"],
    enabled: bool = False,
) -> dict[str, Any] | None:
    """Compare one changed condition using recorded dev cases, without running them.

    Case keys identify the same fixture/trial in both arms. Retain host blocks
    and fixture failures but exclude them from capability comparisons. Report
    time and token differences only for jointly verified, measured pairs.
    """
    if enabled is not True:
        return None
    a, b = _provenance(control), _provenance(variant)
    if (a["host_id"], a["protocol_sha256"]) != (b["host_id"], b["protocol_sha256"]):
        raise ValueError("Paired arms must have the same host and frozen protocol")
    changes = {field for field in a if a[field] != b[field]}
    if not changes or not changes <= _VARIABLE_FIELDS.get(vary, set()):
        raise ValueError("Paired dev measurements must change exactly one declared condition")
    if (
        not control_cases or control_cases.keys() != variant_cases.keys()
        or any(not isinstance(key, str) or not key.strip() for key in control_cases)
    ):
        raise ValueError("Paired arms must record the same non-empty set of case IDs")

    cases = []
    summary = dict.fromkeys((
        "comparable_n", "control_verified_n", "variant_verified_n",
        "control_only_verified_n", "variant_only_verified_n", "jointly_verified_n",
    ), 0)
    measured_capacities = set()
    for case_id in sorted(control_cases):
        left, right = _measurement(control_cases[case_id], a), _measurement(variant_cases[case_id], b)
        measured_capacities.update(record["gpu_total_mib"] for record in (left, right)
                                   if record["gpu_total_mib"] is not None)
        if len(measured_capacities) > 1:
            raise ValueError("Paired measurements disagree on GPU capacity")
        lhs_ok, rhs_ok = left["status"] == "verified", right["status"] == "verified"
        comparable = left["status"] in _COMPARABLE and right["status"] in _COMPARABLE
        joint = lhs_ok and rhs_ok
        summary["comparable_n"] += comparable
        summary["control_verified_n"] += lhs_ok
        summary["variant_verified_n"] += rhs_ok
        summary["control_only_verified_n"] += comparable and lhs_ok and not rhs_ok
        summary["variant_only_verified_n"] += comparable and rhs_ok and not lhs_ok
        summary["jointly_verified_n"] += joint
        cases.append({
            "case_id": case_id, "control": left, "variant": right, "comparable": comparable,
            "elapsed_delta_ms": _delta(left, right, "elapsed_ms") if joint else None,
            "output_tokens_delta": _delta(left, right, "output_tokens") if joint else None,
        })

    elapsed = [pair["elapsed_delta_ms"] for pair in cases if pair["elapsed_delta_ms"] is not None]
    tokens = [pair["output_tokens_delta"] for pair in cases if pair["output_tokens_delta"] is not None]
    return {
        "meta": {"slice_role": "dev", "varied": vary, "control": a, "variant": b},
        "summary": {
            "paired_n": len(cases), **summary,
            "elapsed_delta_n": len(elapsed), "mean_elapsed_delta_ms": mean(elapsed) if elapsed else None,
            "token_delta_n": len(tokens), "mean_output_tokens_delta": mean(tokens) if tokens else None,
        },
        "cases": cases,
    }
