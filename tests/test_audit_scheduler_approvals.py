"""Offline audit of desktop DAG wave scheduling, already-verified routing and resume drift."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from hivo.desktop.dag_scheduler import (
    DependencyTaskScheduler,
    ResumeConflictError,
    RunLifecycleController,
)
from hivo.desktop.intake_router import IntakeRouter
from hivo.desktop.protocol import PlanSnapshot, PlanTaskItem


def _task(task_id: str, files: tuple[str, ...], depends_on: tuple[str, ...] = ()) -> PlanTaskItem:
    return PlanTaskItem(
        task_id, task_id, f"Task {task_id}", files, depends_on, (), "pending", "not_run", None,
    )


def _plan(*tasks: PlanTaskItem) -> PlanSnapshot:
    return PlanSnapshot("diamond", "diamond goal", tasks, "plan-hash", "state-hash", 0, True)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class DiamondDagWaveTests(unittest.TestCase):
    """A -> {B, C, D} -> E where B and C overlap on shared.py; D is write-disjoint."""

    def setUp(self) -> None:
        self.scheduler = DependencyTaskScheduler(_plan(
            _task("A", ("a.py",)),
            _task("B", ("shared.py", "b.py"), ("A",)),
            _task("C", ("shared.py",), ("A",)),
            _task("D", ("d.py",), ("A",)),
            _task("E", ("e.py",), ("B", "C", "D")),
        ))

    def _run_wave(self, expected: tuple[str, ...]) -> tuple[str, ...]:
        wave = tuple(task.task_id for task in self.scheduler.next_wave())
        self.assertEqual(wave, expected)
        return wave

    def test_overlapping_writers_are_serialized_and_dependencies_respected(self) -> None:
        executed: list[tuple[str, ...]] = []
        for expected in (("A",), ("B", "D"), ("C",), ("E",)):
            wave = self._run_wave(expected)
            executed.append(wave)
            self.assertEqual(self.scheduler.next_wave(), (), "no new wave while one is in flight")
            files = [f for task in self.scheduler.tasks if task.task_id in wave for f in task.target_files]
            self.assertEqual(len(files), len(set(files)), "a wave must be write-disjoint")
            for task_id in wave:
                self.scheduler.complete_task(task_id, "completed")

        self.assertEqual(self.scheduler.next_wave(), ())
        self.assertEqual([task_id for wave in executed for task_id in wave], ["A", "B", "D", "C", "E"])
        self.assertTrue(all(task.status == "completed" for task in self.scheduler.tasks))

    def test_conflict_report_names_shared_path_and_owners(self) -> None:
        self._run_wave(("A",))
        self.scheduler.complete_task("A", "completed")
        ready = tuple(task for task in self.scheduler.tasks if task.status == "pending" and task.depends_on == ("A",))
        self.assertEqual(self.scheduler.detect_file_conflicts(ready), {"shared.py": ("B", "C")})

    def test_deferred_writer_not_starved_by_later_conflicting_task(self) -> None:
        scheduler = DependencyTaskScheduler(_plan(
            _task("B", ("a.py",)),
            _task("C", ("a.py", "b.py")),
            _task("D", ("b.py",)),
        ))
        self.assertEqual([t.task_id for t in scheduler.next_wave()], ["B"])
        scheduler.complete_task("B", "completed")
        self.assertEqual([t.task_id for t in scheduler.next_wave()], ["C"])
        scheduler.complete_task("C", "completed")
        self.assertEqual([t.task_id for t in scheduler.next_wave()], ["D"])

    def test_failure_blocks_transitive_dependents_but_not_independent_branch(self) -> None:
        self._run_wave(("A",))
        self.scheduler.complete_task("A", "completed")
        self._run_wave(("B", "D"))
        self.scheduler.complete_task("B", "failed")
        self.scheduler.complete_task("D", "completed")
        statuses = {task.task_id: task.status for task in self.scheduler.tasks}
        self.assertEqual(statuses["C"], "pending")
        self.assertEqual(statuses["E"], "blocked")
        self.assertEqual(tuple(t.task_id for t in self.scheduler.next_wave()), ("C",))


class AlreadyVerifiedZeroMutationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.target = self.root / "hello.html"
        self.target.write_bytes(b"<h1>Hello World</h1>\n")
        self.router = IntakeRouter(workspace_id="ws", session_id="s", run_id="r")

    def _route(self):
        route = self.router.classify_and_compile_request(
            "Create hello.html with Hello World", self.root, approval_policy="autopilot",
        )
        self.assertIsNone(route.blocked_reason)
        # Replacing the pre-existing file is gated, so nothing is mutable before approval.
        self.assertEqual([r.target_type for r in route.approval_requests], ["overwrite"])
        self.assertEqual(route.approval_requests[0].target_files, ("hello.html",))
        self.assertEqual(route.allowed_mutation_files, ())
        return route

    def test_already_verified_has_zero_mutations_and_blocks_writes(self) -> None:
        route = self._route()
        before = self.target.read_bytes()
        verified = self.router.mark_already_verified(route, self.root, lambda _root: 100)

        self.assertTrue(verified.already_verified)
        self.assertEqual(verified.verification_status, "already_verified")
        self.assertEqual(verified.allowed_mutation_files, ())
        self.assertEqual(verified.approval_requests, ())
        self.assertFalse(verified.requires_approval)

        decision = self.router.check_action_approval(
            "write_file", self.root, ["hello.html"], route=verified,
        )
        self.assertEqual(decision.blocked_reason, "ALREADY_VERIFIED")
        self.assertFalse(decision.allowed)
        self.assertEqual(self.target.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["hello.html"])

    def test_below_100_percent_keeps_route_mutable(self) -> None:
        route = self._route()
        result = self.router.mark_already_verified(route, self.root, lambda _root: 99.9)
        self.assertFalse(result.already_verified)
        self.assertEqual(result.approval_requests, route.approval_requests)
        self.assertEqual(result.verification_status, "not_run")

    def test_workspace_change_during_check_voids_already_verified(self) -> None:
        route = self._route()

        def racing_check(_root: Path) -> float:
            self.target.write_bytes(b"<h1>changed</h1>\n")
            return 100

        result = self.router.mark_already_verified(route, self.root, racing_check)
        self.assertFalse(result.already_verified)
        self.assertEqual(result.approval_requests, route.approval_requests)


class PauseResumeDriftTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "src").mkdir()
        self.tracked = self.root / "src" / "app.py"
        self.other = self.root / "src" / "other.py"
        self.tracked.write_bytes(b"print('v1')\n")
        self.other.write_bytes(b"print('other')\n")
        self.hashes = {
            "src/app.py": _sha256(b"print('v1')\n"),
            "src/other.py": _sha256(b"print('other')\n"),
        }

    def _pause(self) -> RunLifecycleController:
        controller = RunLifecycleController()
        controller.transition("running")
        with controller.step():
            controller.request_pause()
            self.assertEqual(controller.status, "pausing")
        self.assertEqual(controller.status, "paused")
        return controller

    def test_unchanged_workspace_resumes(self) -> None:
        controller = self._pause()
        controller.resume(self.root, self.hashes, True)
        self.assertEqual(controller.status, "running")

    def test_modified_tracked_file_reports_exact_path_and_blocks_resume(self) -> None:
        controller = self._pause()
        self.tracked.write_bytes(b"print('tampered')\n")

        with self.assertRaises(ResumeConflictError) as ctx:
            RunLifecycleController.revalidate_before_resume(self.root, self.hashes, True)
        self.assertEqual(ctx.exception.changed_paths, ("src/app.py",))

        with self.assertRaises(ResumeConflictError) as ctx:
            controller.resume(self.root, self.hashes, True)
        self.assertEqual(ctx.exception.changed_paths, ("src/app.py",))
        self.assertEqual(controller.status, "paused")

    def test_deleted_tracked_file_is_reported(self) -> None:
        self.other.unlink()
        with self.assertRaises(ResumeConflictError) as ctx:
            RunLifecycleController.revalidate_before_resume(self.root, self.hashes, True)
        self.assertEqual(ctx.exception.changed_paths, ("src/other.py",))

    def test_unexpected_creation_of_expected_absent_file_is_reported(self) -> None:
        hashes = {**self.hashes, "src/new.py": None}
        RunLifecycleController.revalidate_before_resume(self.root, hashes, True)
        (self.root / "src" / "new.py").write_bytes(b"x")
        with self.assertRaises(ResumeConflictError) as ctx:
            RunLifecycleController.revalidate_before_resume(self.root, hashes, True)
        self.assertEqual(ctx.exception.changed_paths, ("src/new.py",))

    def test_escaping_path_and_missing_permission_fail_closed(self) -> None:
        with self.assertRaises(ResumeConflictError) as ctx:
            RunLifecycleController.revalidate_before_resume(self.root, {"../outside.txt": None}, True)
        self.assertEqual(ctx.exception.changed_paths, ("../outside.txt",))
        with self.assertRaises(PermissionError):
            RunLifecycleController.revalidate_before_resume(self.root, self.hashes, False)

    def test_direct_transition_to_running_bypasses_nothing(self) -> None:
        controller = self._pause()
        with self.assertRaises(ValueError):
            controller.transition("running")
        self.assertEqual(controller.status, "paused")


if __name__ == "__main__":
    unittest.main()
