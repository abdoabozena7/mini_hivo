"""Dependency-aware desktop task waves and cooperative run control.

DAG scheduling concepts adapted from coding_agent/agent/scheduler.py
(MIT License, Copyright (c) 2026 Abdelrahman Abozena; see THIRD_PARTY_NOTICES.md).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from graphlib import CycleError, TopologicalSorter
from hashlib import file_digest
from os.path import normcase, normpath
from pathlib import Path
from stat import S_ISREG
from threading import Event, Lock

from .protocol import RUN_STATUSES, PlanSnapshot, PlanTaskItem, RunStatus


_TASK_SUCCESSES = {"completed", "verified", "already_verified"}
_TASK_FAILURES = {"failed", "blocked", "failed_provider", "cancelled"}
_TASK_OUTCOMES = _TASK_SUCCESSES | _TASK_FAILURES

_REVALIDATE_STATES = {"paused", "waiting_approval"}
_RUN_TRANSITIONS: dict[RunStatus, set[RunStatus]] = {
    "idle": {"running"},
    "running": {
        "pausing", "waiting_clarification", "waiting_approval", "cancelled",
        "completed", "verified", "already_verified", "failed", "failed_provider",
    },
    "pausing": {"paused", "cancelled"},
    "paused": {"running", "cancelled"},
    "waiting_clarification": {"running", "cancelled"},
    "waiting_approval": {"running", "cancelled"},
    "completed": set(),
    "verified": set(),
    "already_verified": set(),
    "cancelled": set(),
    "failed": set(),
    "failed_provider": set(),
}
_FileHashes = Mapping[str | Path, str | None]


class CycleDetectedError(ValueError):
    """The plan has a circular prerequisite, including a possible self-loop."""

    def __init__(self, cycle: Iterable[str]) -> None:
        self.cycle = tuple(cycle)
        super().__init__(f"Dependency cycle: {' -> '.join(self.cycle)}")


class ResumeConflictError(RuntimeError):
    """Tracked workspace paths differ from the checkpoint or cannot be verified."""

    def __init__(self, changed_paths: Iterable[str]) -> None:
        self.changed_paths = tuple(sorted(set(changed_paths)))
        paths = ", ".join(self.changed_paths)
        super().__init__(f"Workspace paths changed or could not be verified: {paths}")


def _file_keys(task: PlanTaskItem) -> dict[str, None]:
    return dict.fromkeys(normcase(normpath(path)) for path in task.target_files)


class DependencyTaskScheduler:
    """Dispatch one wave at a time; the caller runs its tasks and reports outcomes.

    A plan may start with pending tasks and terminal outcomes. File ownership is
    lexical on the host; callers must supply consistent workspace-relative paths.
    """

    def __init__(self, plan: PlanSnapshot) -> None:
        self._tasks: dict[str, PlanTaskItem] = {}
        for task in plan.tasks:
            if task.task_id in self._tasks:
                raise ValueError(f"Duplicate task_id {task.task_id!r}")
            self._tasks[task.task_id] = task

        self._dependents: dict[str, list[str]] = {task_id: [] for task_id in self._tasks}
        for task in plan.tasks:
            for dependency in dict.fromkeys(task.depends_on):
                if dependency not in self._tasks:
                    raise ValueError(f"Unknown dependency {dependency!r} for task {task.task_id!r}")
                self._dependents[dependency].append(task.task_id)
        try:
            TopologicalSorter({task.task_id: task.depends_on for task in plan.tasks}).prepare()
        except CycleError as error:
            raise CycleDetectedError(error.args[1]) from error

        for task in plan.tasks:
            if task.status != "pending" and task.status not in _TASK_OUTCOMES:
                raise ValueError(f"Unsupported initial status {task.status!r} for task {task.task_id!r}")
        self._lock = Lock()
        self._in_flight: set[str] = set()
        self._block_dependents(task.task_id for task in plan.tasks if task.status in _TASK_FAILURES)

    @property
    def tasks(self) -> tuple[PlanTaskItem, ...]:
        """Return current task records in plan order without changing the original DTOs."""
        with self._lock:
            return tuple(self._tasks.values())

    def _ready_tasks(self) -> Iterator[PlanTaskItem]:
        for task in self._tasks.values():
            if task.status == "pending" and all(
                self._tasks[dependency].status in _TASK_SUCCESSES for dependency in task.depends_on
            ):
                yield task

    def detect_file_conflicts(
        self, ready_tasks: Iterable[PlanTaskItem] | None = None,
    ) -> dict[str, tuple[str, ...]]:
        """Map shared normalized paths to owner IDs in ready-task order."""
        if ready_tasks is None:
            with self._lock:
                ready_tasks = tuple(self._ready_tasks())
        owners: dict[str, list[str]] = {}
        for task in ready_tasks:
            for path in _file_keys(task):
                owners.setdefault(path, []).append(task.task_id)
        return {path: tuple(ids) for path, ids in owners.items() if len(ids) > 1}

    def next_wave(self) -> tuple[PlanTaskItem, ...]:
        """Reserve write-disjoint ready tasks once the previous wave has drained."""
        with self._lock:
            if self._in_flight:
                return ()
            wave: list[PlanTaskItem] = []
            earlier_files: set[str] = set()
            for task in self._ready_tasks():
                files = _file_keys(task)
                if earlier_files.isdisjoint(files):
                    started = replace(task, status="running")
                    self._tasks[task.task_id] = started
                    self._in_flight.add(task.task_id)
                    wave.append(started)
                # A deferred writer still has priority over later conflicting tasks.
                earlier_files.update(files)
            return tuple(wave)

    def complete_task(self, task_id: str, status: str) -> None:
        """Report a terminal outcome, or block a pending task before dispatch."""
        if status not in _TASK_OUTCOMES:
            raise ValueError(f"Invalid task outcome {status!r}")
        with self._lock:
            task = self._tasks[task_id]
            blocking_pending_task = task.status == "pending" and status == "blocked"
            if task_id not in self._in_flight and not blocking_pending_task:
                raise ValueError(f"Task {task_id!r} cannot finish from {task.status!r}")
            self._tasks[task_id] = replace(task, status=status)
            self._in_flight.discard(task_id)
            if status in _TASK_FAILURES:
                self._block_dependents((task_id,))

    def _block_dependents(self, roots: Iterable[str]) -> None:
        queue = deque(roots)
        while queue:
            for task_id in self._dependents[queue.popleft()]:
                task = self._tasks[task_id]
                if task.status == "pending":
                    self._tasks[task_id] = replace(task, status="blocked")
                    queue.append(task_id)


def _workspace_file_hash(workspace: Path, tracked_path: str | Path) -> str | None:
    candidate = workspace / tracked_path
    resolved = candidate.resolve()
    if not resolved.is_relative_to(workspace):
        raise ValueError("Tracked path escapes the workspace")
    try:
        mode = resolved.stat().st_mode
    except FileNotFoundError:
        if candidate.is_symlink():
            raise
        return None
    if not S_ISREG(mode):
        raise ValueError("Tracked path is not a regular file")
    with resolved.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


class RunLifecycleController:
    """Guard a single run. Wrap each executing tool/task step in ``step()``."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._status: RunStatus = "idle"
        self._active_steps = 0
        self._version = 0
        self.cancel_event = Event()

    @property
    def status(self) -> RunStatus:
        with self._lock:
            return self._status

    def transition(self, status: RunStatus) -> None:
        """Start, wait, or finish a run; guarded resumes must use ``resume()``."""
        with self._lock:
            if status == "running" and self._status in _REVALIDATE_STATES:
                raise ValueError("Use resume() to revalidate the workspace before entering running")
            self._transition_locked(status)

    def _transition_locked(self, status: RunStatus) -> None:
        if status not in RUN_STATUSES or status not in _RUN_TRANSITIONS[self._status]:
            raise ValueError(f"Invalid run transition {self._status!r} -> {status!r}")
        if self._active_steps and status != "pausing":
            raise ValueError(f"Cannot enter {status!r} while steps are active")
        if status == "cancelled":
            self.cancel_event.set()
        elif self.cancel_event.is_set():
            raise ValueError("Run cancellation has been requested")
        self._status = status
        self._version += 1

    def request_pause(self) -> None:
        """Stop admitting new steps without interrupting any in-flight writes."""
        with self._lock:
            if self._status not in {"pausing", "paused"}:
                self._transition_locked("pausing")

    def request_cancel(self) -> None:
        """Signal cancellation; the next quiescent safe point acknowledges it."""
        with self._lock:
            self.cancel_event.set()

    def safe_point(self) -> RunStatus:
        """Acknowledge pause or cancellation only when all active steps are done."""
        with self._lock:
            self._reach_safe_point_locked()
            return self._status

    def _reach_safe_point_locked(self) -> None:
        if self._active_steps:
            return
        if self.cancel_event.is_set() and "cancelled" in _RUN_TRANSITIONS[self._status]:
            self._transition_locked("cancelled")
        elif self._status == "pausing":
            self._transition_locked("paused")

    @contextmanager
    def step(self) -> Iterator[None]:
        """Admit a running step and reach a safe point after its final side effect."""
        with self._lock:
            self._reach_safe_point_locked()
            if self._status != "running" or self.cancel_event.is_set():
                raise ValueError(f"Cannot start a step while {self._status!r} or cancelling")
            self._active_steps += 1
        try:
            yield
        finally:
            with self._lock:
                self._active_steps -= 1
                self._reach_safe_point_locked()

    @staticmethod
    def revalidate_before_resume(
        workspace_root: str | Path,
        expected_file_hashes: _FileHashes,
        has_workspace_permission: bool,
    ) -> None:
        """Check permission and current SHA-256 digests (``None`` means absent)."""
        if has_workspace_permission is not True:
            raise PermissionError("Workspace permission is required to resume")
        workspace = Path(workspace_root).resolve(strict=True)
        if not workspace.is_dir():
            raise NotADirectoryError(f"Workspace is not a directory: {workspace}")
        changed: list[str] = []
        for tracked_path, expected in expected_file_hashes.items():
            try:
                actual = _workspace_file_hash(workspace, tracked_path)
            except (OSError, ValueError, RuntimeError):
                changed.append(str(tracked_path))
            else:
                if actual != (expected.lower() if expected is not None else None):
                    changed.append(str(tracked_path))
        if changed:
            raise ResumeConflictError(changed)

    def resume(
        self,
        workspace_root: str | Path,
        expected_file_hashes: _FileHashes,
        has_workspace_permission: bool,
    ) -> None:
        """Resume a paused or approval-waiting run after a fresh workspace check."""
        with self._lock:
            if self._status not in _REVALIDATE_STATES:
                raise ValueError(f"Cannot resume a run while {self._status!r}")
            if self.cancel_event.is_set():
                raise ValueError("Run cancellation has been requested")
            version = self._version
        self.revalidate_before_resume(workspace_root, expected_file_hashes, has_workspace_permission)
        with self._lock:
            if version != self._version:
                raise ValueError("Run state changed during resume revalidation")
            self._transition_locked("running")
