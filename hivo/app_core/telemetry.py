"""Normalize engine progress into immutable application-facing agent nodes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .redaction import _public_text

_SWARM_EVENTS = {"stage_started", "stage_completed", "layer_catch"}
_WORKER_EVENTS = {"worker_started", "worker_finished"}
_WORKER_STATUS = {"done": "completed", "completed": "completed", "verified": "completed", "cancelled": "cancelled"}
_SWARM_WORKER = "swarm:worker:"


@dataclass(frozen=True)
class NormalizedAgentNode:
    node_id: str
    parent_id: str | None
    role: str
    kind: str
    label: str
    depth: int
    status: str
    target_files: tuple[str, ...] = ()
    changed_files: tuple[str, ...] = ()
    current_action: str | None = None
    summary: str | None = None


def _paths(value: Any) -> tuple[str, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return ()
    return tuple(file for file in value if isinstance(file, str) and file.strip())


def _text(value: Any) -> str | None:
    return _public_text(value) if isinstance(value, str) else None


def normalize_swarm_stage_event(
    event: str, data: Mapping[str, Any], *, cancelled: bool = False,
) -> NormalizedAgentNode | None:
    """Preserve stage context without conflating staged modules with verified changes."""
    node_id = data.get("node_id")
    if event not in _SWARM_EVENTS or not isinstance(node_id, str) or not node_id.strip():
        return None
    module = node_id[len(_SWARM_WORKER):] if node_id.startswith(_SWARM_WORKER) else ""
    role = _text(data.get("role")) or ("worker" if module else "specialist")
    status = _text(data.get("status")) or ("completed" if event == "stage_completed" else "active")
    if status == "failed" and cancelled:
        status = "cancelled"
    targets = _paths(data.get("target_files"))
    reported_changes = data.get("changed_files", data.get("modified_files"))
    changes = _paths(reported_changes)
    if module and event == "stage_completed" and (
        status == "verified" or (status == "completed" and data.get("verified") is True)
    ):
        targets = targets or (module,)
        if reported_changes is None:
            changes = targets
    depth = data.get("depth")
    return NormalizedAgentNode(
        node_id=node_id,
        parent_id=_text(data.get("parent_id", "swarm:planner" if module else "orchestrator")),
        role=role,
        kind=_text(data.get("kind")) or role,
        label=_text(data.get("label")) or node_id,
        depth=depth if type(depth) is int and depth >= 0 else (2 if module else 1),
        status=status,
        target_files=targets,
        changed_files=changes,
        current_action=_text(data.get("current_action")),
        summary=_text(data.get("summary")),
    )


def normalize_worker_lifecycle_event(event: str, data: Mapping[str, Any]) -> NormalizedAgentNode | None:
    """Translate hybrid worker start/end events, preserving the reported file delta."""
    dispatch = data.get("dispatch_index", 0)
    if event not in _WORKER_EVENTS or type(dispatch) is not int or dispatch < 0:
        return None
    finished = event == "worker_finished"
    status = _WORKER_STATUS.get(_text(data.get("status")), "failed") if finished else "active"
    return NormalizedAgentNode(
        node_id=f"worker:{dispatch}", parent_id="orchestrator", role="worker", kind="worker",
        label=_text(data.get("label")) or "Local worker", depth=1, status=status,
        target_files=_paths(data.get("target_files")),
        changed_files=_paths(data.get("modified_files")) if finished else (),
        current_action=_text(data.get("current_action")), summary=_text(data.get("summary")),
    )
