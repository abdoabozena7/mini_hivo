"""Verify a trusted local SWE-bench JSON export against a frozen manifest."""

from __future__ import annotations

from hashlib import sha256
import json
from os import PathLike
from pathlib import Path
import re
from typing import Any

from .manifest import BenchmarkManifest, BenchmarkRole

_DATASET_SHA = re.compile(r"sha256:[0-9a-f]{64}")
_GIT_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("dataset JSON contains a duplicate object key")
        result[key] = value
    return result


def _invalid_constant(_: str) -> None:
    raise ValueError("dataset JSON contains a non-finite numeric constant")


def load_pinned_rows(
    path: str | PathLike[str], *, manifest: BenchmarkManifest, role: BenchmarkRole,
) -> tuple[dict[str, Any], ...]:
    """Verify exact UTF-8 bytes, then return the role's rows in manifest order.

    The file is a top-level JSON array of SWE-bench row objects. Additional
    unselected rows are allowed, but all instance IDs must be unambiguous. A
    dataset repository revision is not a byte pin and cannot authorize replay.
    """
    selected = manifest.ids_for(role)
    if not selected:
        raise ValueError(f"the {role} split is empty")
    if not _DATASET_SHA.fullmatch(manifest.dataset_revision):
        raise ValueError("manifest.dataset_revision must be sha256:<hex> of the exact dataset file bytes")

    data = Path(path).read_bytes()
    if f"sha256:{sha256(data).hexdigest()}" != manifest.dataset_revision:
        raise ValueError("dataset file SHA-256 does not match manifest.dataset_revision")
    try:
        rows = json.loads(
            data.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_invalid_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("dataset file must contain valid UTF-8 JSON rows") from None
    if not isinstance(rows, list):
        raise ValueError("dataset file must be a JSON array of rows")

    by_id: dict[str, dict[str, Any]] = {}
    for index, row in enumerate(rows, start=1):
        instance_id = row.get("instance_id") if isinstance(row, dict) else None
        if (
            not isinstance(instance_id, str)
            or not instance_id
            or not instance_id.isprintable()
            or instance_id != instance_id.strip()
        ):
            raise ValueError(f"dataset row {index} must have a nonempty printable instance_id")
        if instance_id in by_id:
            raise ValueError(f"duplicate instance_id in dataset row {index}")
        by_id[instance_id] = row

    ordered = []
    for index, instance_id in enumerate(selected, start=1):
        row = by_id.get(instance_id)
        if row is None:
            raise ValueError(f"dataset is missing selected case {index} in the {role} split")
        commit = row.get("base_commit")
        if not isinstance(commit, str) or not _GIT_SHA.fullmatch(commit):
            raise ValueError(f"selected case {index} must have a full lowercase Git base_commit")
        if commit != manifest.cases[instance_id].revision:
            raise ValueError(f"selected case {index} base_commit does not match the manifest case revision")
        ordered.append(row)
    return tuple(ordered)
