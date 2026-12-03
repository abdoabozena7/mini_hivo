"""Offline dependency scheduler and run lifecycle contracts."""

from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from hivo.desktop.dag_scheduler import (
    CycleDetectedError,
    DependencyTaskScheduler,
    ResumeConflictError,
    RunLifecycleController,
)
from hivo.desktop.protocol import PlanSnapshot, PlanTaskItem


def _task(
    task_id: str,
    *target_files: str,
    depends_on: tuple[str, ...] = (),
    status: str = "pending",
) -> PlanTaskItem:
    return PlanTaskItem(
        task_id=task_id,
        title=task_id,
        description="",
        target_files=target_files,
        depends_on=depends_on,
        acceptance_criteria=(),
        status=status,
        verification_status="not_run",
        verification_detail=None,
    )


def _plan(*tasks: PlanTaskItem) -> PlanSnapshot:
    return PlanSnapshot("plan", "Update project files", tasks, "plan-hash", "workspace-hash", 1, True)


def _ids(tasks: tuple[PlanTaskItem, ...]) -> tuple[str, ...]:
    return tuple(task.task_id for task in tasks)


class DependencyTaskSchedulerTests(unittest.TestCase):
    def test_rejects_cycles_even_when_an_independent_task_is_ready(self) -> None:
        for tasks, cycle in (
            ((_task("a", depends_on=("a",)),), {"a"}),
            ((_task("a", depends_on=("b",)), _task("b", depends_on=("a",))), {"a", "b"}),
        ):
            with self.subTest(cycle=cycle):
                with self.assertRaises(CycleDetectedError) as caught:
                    DependencyTaskScheduler(_plan(_task("ready"), *tasks))
                self.assertEqual(set(caught.exception.cycle), cycle)

    def test_rejects_duplicate_and_unknown_ids_before_dispatch(self) -> None:
        with self.assertRaisesRegex(ValueError, "Duplicate task_id.*same"):
            DependencyTaskScheduler(_plan(_task("same"), _task("same", "other.txt")))
        with self.assertRaisesRegex(ValueError, "Unknown dependency.*missing.*child"):
            DependencyTaskScheduler(_plan(_task("ready"), _task("child", depends_on=("missing",))))

    def test_writes_are_packed_by_plan_order_without_conflicts(self) -> None:
        plan = _plan(
            _task("first", "x.txt", "x.txt"),
            _task("second", "x.txt", "y.txt"),
            _task("third", "y.txt"),
            _task("independent", "z.txt"),
        )
        scheduler = DependencyTaskScheduler(plan)
        self.assertEqual(scheduler.detect_file_conflicts(), {
            "x.txt": ("first", "second"),
            "y.txt": ("second", "third"),
        })
        wave = scheduler.next_wave()
        self.assertEqual(_ids(wave), ("first", "independent"))
        self.assertTrue(all(task.status == "running" for task in wave))
        scheduler.complete_task("first", "completed")
        self.assertEqual(scheduler.next_wave(), ())  # The other writer is still in flight.
        scheduler.complete_task("independent", "verified")
        self.assertEqual(_ids(scheduler.next_wave()), ("second",))
        scheduler.complete_task("second", "completed")
        self.assertEqual(_ids(scheduler.next_wave()), ("third",))
        scheduler.complete_task("third", "completed")
        self.assertEqual(scheduler.next_wave(), ())
        self.assertEqual(plan.tasks[0].status, "pending")

    def test_workspace_path_aliases_cannot_run_in_the_same_wave(self) -> None:
        path = str(Path("src", "main.py"))
        alias = str(Path("src", "nested", "..", "main.py"))
        scheduler = DependencyTaskScheduler(_plan(_task("first", path), _task("alias", alias)))
        self.assertEqual(tuple(scheduler.detect_file_conflicts().values()), (("first", "alias"),))
        self.assertEqual(_ids(scheduler.next_wave()), ("first",))
        scheduler.complete_task("first", "completed")
        self.assertEqual(_ids(scheduler.next_wave()), ("alias",))

    def test_only_tasks_with_successful_dependencies_are_ready(self) -> None:
        scheduler = DependencyTaskScheduler(_plan(
            _task("child", "shared.txt", depends_on=("parent", "cached")),
            _task("cached", status="already_verified"),
            _task("parent", "shared.txt"),
        ))
        self.assertEqual(scheduler.detect_file_conflicts(), {})
        self.assertEqual(_ids(scheduler.next_wave()), ("parent",))
        with self.assertRaises(ValueError):
            scheduler.complete_task("child", "completed")
        scheduler.complete_task("parent", "verified")
        self.assertEqual(_ids(scheduler.next_wave()), ("child",))

    def test_failed_or_blocked_dependency_cascades_through_pending_tasks(self) -> None:
        for outcome in ("failed", "blocked"):
            with self.subTest(outcome=outcome):
                scheduler = DependencyTaskScheduler(_plan(
                    _task("grandchild", depends_on=("child",)),
                    _task("child", depends_on=("parent", "independent")),
                    _task("parent"),
                    _task("independent"),
                ))
                self.assertEqual(_ids(scheduler.next_wave()), ("parent", "independent"))
                scheduler.complete_task("parent", outcome)
                self.assertEqual([task.status for task in scheduler.tasks], [
                    "blocked", "blocked", outcome, "running",
                ])
                scheduler.complete_task("independent", "completed")
                self.assertEqual(scheduler.next_wave(), ())

    def test_preblocked_task_prevents_dispatch_of_its_descendants(self) -> None:
        scheduler = DependencyTaskScheduler(_plan(
            _task("child", depends_on=("parent",)),
            _task("parent", status="blocked"),
        ))
        self.assertEqual(scheduler.next_wave(), ())
        self.assertEqual([task.status for task in scheduler.tasks], ["blocked", "blocked"])


class RunLifecycleControllerTests(unittest.TestCase):
    def _workspace(self) -> Path:
        return Path(self.enterContext(TemporaryDirectory(dir=".", prefix="desktop-lifecycle-")))

    def test_pause_drains_an_active_write_before_revalidation_and_resume(self) -> None:
        workspace = self._workspace()
        target = workspace / "output.txt"
        controller = RunLifecycleController()
        controller.transition("running")
        started, finish = Event(), Event()

        def write_step() -> None:
            with controller.step(), target.open("wb") as stream:
                stream.write(b"first ")
                stream.flush()
                started.set()
                if not finish.wait(5):
                    raise TimeoutError("Test did not release the active writer")
                stream.write(b"second\r\n")

        with ThreadPoolExecutor(max_workers=1) as executor:
            write = executor.submit(write_step)
            try:
                self.assertTrue(started.wait(5))
                controller.request_pause()
                self.assertEqual(controller.safe_point(), "pausing")
                with self.assertRaises(ValueError):
                    controller.transition("paused")
                with self.assertRaises(ValueError), controller.step():
                    self.fail("A new step was admitted while pausing")
            finally:
                finish.set()
            write.result(5)

        self.assertEqual(controller.status, "paused")
        expected = b"first second\r\n"
        self.assertEqual(target.read_bytes(), expected)
        with self.assertRaises(ValueError):
            controller.transition("running")
        controller.resume(workspace, {"output.txt": sha256(expected).hexdigest()}, True)
        with controller.step():
            self.assertEqual(controller.status, "running")

    def test_cancellation_stops_new_steps_and_waits_for_in_flight_steps(self) -> None:
        controller = RunLifecycleController()
        controller.transition("running")
        with controller.step():
            with controller.step():
                controller.request_pause()
                controller.request_cancel()
                self.assertTrue(controller.cancel_event.is_set())
                self.assertEqual(controller.safe_point(), "pausing")
                with self.assertRaises(ValueError), controller.step():
                    self.fail("A new step was admitted after cancellation")
            self.assertEqual(controller.status, "pausing")
        self.assertEqual(controller.status, "cancelled")
        with self.assertRaises(ValueError):
            controller.transition("completed")

    def test_cancel_can_finish_while_a_run_is_waiting(self) -> None:
        for state in ("paused", "waiting_approval", "waiting_clarification"):
            with self.subTest(state=state):
                controller = RunLifecycleController()
                controller.transition("running")
                if state == "paused":
                    controller.request_pause()
                    self.assertEqual(controller.safe_point(), "paused")
                else:
                    controller.transition(state)
                controller.request_cancel()
                self.assertEqual(controller.safe_point(), "cancelled")
                with self.assertRaises(ValueError):
                    controller.transition("running")

    def test_clarification_returns_to_running_but_terminal_outcomes_do_not(self) -> None:
        for terminal in (
            "cancelled", "completed", "verified", "already_verified", "failed", "failed_provider",
        ):
            with self.subTest(terminal=terminal):
                controller = RunLifecycleController()
                with self.assertRaises(ValueError):
                    controller.transition(terminal)
                controller.transition("running")
                controller.transition("waiting_clarification")
                with self.assertRaises(ValueError), controller.step():
                    self.fail("A step was admitted while waiting for clarification")
                controller.transition("running")
                controller.transition(terminal)
                self.assertEqual(controller.safe_point(), terminal)
                with self.assertRaises(ValueError):
                    controller.transition("running")

    def test_resume_reports_modified_deleted_and_unexpected_files_in_both_states(self) -> None:
        for state in ("paused", "waiting_approval"):
            with self.subTest(state=state):
                workspace = self._workspace()
                expected: dict[str, str | None] = {
                    name: sha256(b"old").hexdigest()
                    for name in ("tracked.txt", "deleted.txt", "unchanged.txt")
                }
                for name in expected:
                    (workspace / name).write_bytes(b"old")
                expected["created.txt"] = None
                controller = RunLifecycleController()
                controller.transition("running")
                if state == "paused":
                    controller.request_pause()
                    self.assertEqual(controller.safe_point(), "paused")
                else:
                    controller.transition(state)
                with self.assertRaises(ValueError):
                    controller.transition("running")

                controller.revalidate_before_resume(workspace, expected, True)
                (workspace / "tracked.txt").write_bytes(b"new")
                (workspace / "deleted.txt").unlink()
                (workspace / "created.txt").write_bytes(b"external")
                with self.assertRaises(ResumeConflictError) as caught:
                    controller.resume(workspace, expected, True)
                changes = ("created.txt", "deleted.txt", "tracked.txt")
                self.assertEqual(caught.exception.changed_paths, changes)
                for name in changes:
                    self.assertIn(name, str(caught.exception))
                self.assertEqual(controller.status, state)
                self.assertEqual((workspace / "tracked.txt").read_bytes(), b"new")

                expected.update(
                    {"tracked.txt": sha256(b"new").hexdigest(), "deleted.txt": None,
                     "created.txt": sha256(b"external").hexdigest()},
                )
                controller.resume(workspace, expected, True)
                self.assertEqual(controller.status, "running")

    def test_revoked_workspace_permission_prevents_resume(self) -> None:
        workspace = self._workspace()
        controller = RunLifecycleController()
        controller.transition("running")
        controller.transition("waiting_approval")
        with self.assertRaises(PermissionError):
            controller.resume(workspace, {}, False)
        self.assertEqual(controller.status, "waiting_approval")

    def test_revalidation_rejects_paths_outside_the_workspace_even_with_matching_hashes(self) -> None:
        parent = self._workspace()
        workspace = parent / "workspace"
        workspace.mkdir()
        (parent / "outside.txt").write_bytes(b"same")
        relative_escape = Path("..", "outside.txt")
        with self.assertRaises(ResumeConflictError) as caught:
            RunLifecycleController.revalidate_before_resume(
                workspace, {relative_escape: sha256(b"same").hexdigest()}, True,
            )
        self.assertEqual(caught.exception.changed_paths, (str(relative_escape),))


if __name__ == "__main__":
    unittest.main()
