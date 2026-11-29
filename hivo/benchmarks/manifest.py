"""Load a frozen benchmark cohort from a UTF-8 JSON manifest.

With ``schema_version: 1``, declare ``dataset`` and its ``dataset_revision``,
``images`` (key to digest-qualified reference), and ``cases`` (task ID to
``image`` key and ``revision``). ``splits`` lists exact, ordered IDs for
``dev``, ``held-out``, and ``release``; each case belongs to exactly one.
``budgets`` and ``provenance`` use the fields of the corresponding types below.

Validation is offline: pins describe the required inputs, not evidence that a
runner fetched those exact inputs or honored the budgets. Record the manifest's
SHA-256 with any evaluation that consumes it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
import json
from os import PathLike
from pathlib import Path
import re
from sys import float_info
from types import MappingProxyType
from typing import Literal


BenchmarkRole = Literal["dev", "held-out", "release"]
_ROLES: tuple[BenchmarkRole, ...] = ("dev", "held-out", "release")
_GIT_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_REVISION = re.compile(rf"{_GIT_SHA.pattern}|sha256:{_SHA256.pattern}")
_IMAGE_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
_IMAGE_REF = re.compile(
    rf"(?:[a-z0-9][a-z0-9.-]*:[0-9]+/)?(?:{_IMAGE_COMPONENT}/)*"
    rf"{_IMAGE_COMPONENT}@sha256:{_SHA256.pattern}"
)


@dataclass(frozen=True, slots=True)
class BenchmarkCase:
    image: str
    revision: str


@dataclass(frozen=True, slots=True)
class BenchmarkBudgets:
    max_orch_turns: int
    max_worker_turns: int
    max_elapsed_sec: float


@dataclass(frozen=True, slots=True)
class BenchmarkProvenance:
    harness_sha: str
    tool_profile_hash: str
    seed: int


@dataclass(frozen=True, slots=True)
class BenchmarkManifest:
    dataset: str
    dataset_revision: str
    images: Mapping[str, str]
    cases: Mapping[str, BenchmarkCase]
    splits: Mapping[BenchmarkRole, tuple[str, ...]]
    budgets: BenchmarkBudgets
    provenance: BenchmarkProvenance
    sha256: str

    def ids_for(self, role: BenchmarkRole) -> tuple[str, ...]:
        """Return the manifest's exact case order, without sampling or fallback."""
        if role not in _ROLES:
            raise ValueError(f"unknown benchmark role {role!r}")
        return self.splits[role]

    def image_for(self, case_id: str) -> str:
        """Return the declared digest-qualified image for a known case."""
        return self.images[self.cases[case_id].image]


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate manifest key {key!r}")
        result[key] = value
    return result


def _object(value: object, field: str, *keys: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    if keys:
        expected = set(keys)
        if value.keys() != expected:
            missing = sorted(expected - value.keys())
            unknown = sorted(value.keys() - expected)
            raise ValueError(f"{field}: missing fields {missing}; unknown fields {unknown}")
    return value


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or not value.isprintable() or value != value.strip():
        raise ValueError(f"{field} must be nonempty printable text without surrounding whitespace")
    return value


def _pin(value: object, field: str, pattern: re.Pattern[str], expected: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"{field} must be {expected}")
    return value


def _integer(value: object, field: str, minimum: int) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{field} must be an integer >= {minimum}")
    return value


def _splits(value: object, cases: Mapping[str, BenchmarkCase]) -> dict[BenchmarkRole, tuple[str, ...]]:
    obj = _object(value, "splits", *_ROLES)
    splits: dict[BenchmarkRole, tuple[str, ...]] = {}
    assigned: dict[str, BenchmarkRole] = {}
    for role in _ROLES:
        ids = obj[role]
        if not isinstance(ids, list):
            raise ValueError(f"splits.{role} must be a list of case IDs")
        selected: list[str] = []
        for value_id in ids:
            case_id = _text(value_id, f"splits.{role} case ID")
            if case_id not in cases:
                raise ValueError(f"splits.{role} contains unknown case {case_id!r}")
            if case_id in assigned:
                if assigned[case_id] == role:
                    raise ValueError(f"splits.{role} contains duplicate case {case_id!r}")
                raise ValueError(f"case {case_id!r} overlaps splits {assigned[case_id]!r} and {role!r}")
            assigned[case_id] = role
            selected.append(case_id)
        splits[role] = tuple(selected)
    if unassigned := cases.keys() - assigned.keys():
        raise ValueError(f"unassigned cases: {sorted(unassigned)}")
    return splits


def load_benchmark_manifest(path: str | PathLike[str]) -> BenchmarkManifest:
    """Return immutable, validated inputs; raise ValueError for an invalid manifest."""
    data = Path(path).read_bytes()
    obj = _object(
        json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object),
        "manifest",
        "schema_version", "dataset", "dataset_revision", "images", "cases",
        "splits", "budgets", "provenance",
    )
    if type(obj["schema_version"]) is not int or obj["schema_version"] != 1:
        raise ValueError("schema_version must be 1")
    revision_format = "a full lowercase Git commit SHA or sha256 digest"
    dataset = _text(obj["dataset"], "dataset")
    dataset_revision = _pin(obj["dataset_revision"], "dataset_revision", _REVISION, revision_format)

    images = {
        _text(key, "image key"): _pin(ref, f"images.{key}", _IMAGE_REF, "a name@sha256:<digest> reference")
        for key, ref in _object(obj["images"], "images").items()
    }
    cases: dict[str, BenchmarkCase] = {}
    for case_id, value in _object(obj["cases"], "cases").items():
        _text(case_id, "case ID")
        field = f"cases.{case_id}"
        case = _object(value, field, "image", "revision")
        image = _text(case["image"], f"{field}.image")
        if image not in images:
            raise ValueError(f"{field} references unknown image {image!r}")
        cases[case_id] = BenchmarkCase(
            image=image,
            revision=_pin(case["revision"], f"{field}.revision", _REVISION, revision_format),
        )
    if not cases:
        raise ValueError("cases must declare at least one benchmark case")
    splits = _splits(obj["splits"], cases)

    budget = _object(obj["budgets"], "budgets", "max_orch_turns", "max_worker_turns", "max_elapsed_sec")
    elapsed = budget["max_elapsed_sec"]
    if isinstance(elapsed, bool) or not isinstance(elapsed, (int, float)) or not 0 < elapsed <= float_info.max:
        raise ValueError("budgets.max_elapsed_sec must be a positive finite number")
    budgets = BenchmarkBudgets(
        max_orch_turns=_integer(budget["max_orch_turns"], "budgets.max_orch_turns", 1),
        max_worker_turns=_integer(budget["max_worker_turns"], "budgets.max_worker_turns", 0),
        max_elapsed_sec=float(elapsed),
    )
    source = _object(obj["provenance"], "provenance", "harness_sha", "tool_profile_hash", "seed")
    provenance = BenchmarkProvenance(
        harness_sha=_pin(source["harness_sha"], "provenance.harness_sha", _GIT_SHA, "a full lowercase Git commit SHA"),
        tool_profile_hash=_pin(source["tool_profile_hash"], "provenance.tool_profile_hash", _SHA256, "a SHA-256 hex digest"),
        seed=_integer(source["seed"], "provenance.seed", 0),
    )
    return BenchmarkManifest(
        dataset=dataset,
        dataset_revision=dataset_revision,
        images=MappingProxyType(images),
        cases=MappingProxyType(cases),
        splits=MappingProxyType(splits),
        budgets=budgets,
        provenance=provenance,
        sha256=sha256(data).hexdigest(),
    )
