"""Offline workspace registry and writer lease tests."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from hivo.desktop.protocol import WorkspaceRecord
from hivo.desktop.workspace_registry import (
    WorkspaceBusyError,
    WorkspaceRegistry,
    WorkspaceWriteLease,
    compute_workspace_id,
)


_CHILD_TRY_LEASE = """
import sys
from pathlib import Path
from hivo.desktop.workspace_registry import WorkspaceBusyError, WorkspaceWriteLease

try:
    with WorkspaceWriteLease(Path(sys.argv[1]), sys.argv[2]):
        print('acquired')
except WorkspaceBusyError:
    print('busy')
"""
_REPO_ROOT = Path(__file__).resolve().parents[1]


class WorkspaceRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        fixture = tempfile.TemporaryDirectory(dir=_REPO_ROOT, prefix="desktop-workspace-test-")
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.project_a = self.root / "Project A"
        self.project_b = self.root / "Project B"
        self.project_a.mkdir()
        self.project_b.mkdir()
        self.db_path = self.root / "AppData" / "state.sqlite3"
        self.locks_dir = self.db_path.parent / "locks"
        self.registry = WorkspaceRegistry(self.db_path)

    def test_canonical_identity_and_persistence_across_registry_instances(self) -> None:
        subdir = self.project_a / "subdir"
        subdir.mkdir()
        spelling = str(Path(os.path.relpath(subdir)) / "..")
        canonical = self.project_a.resolve()
        digest = hashlib.sha256(os.path.normcase(str(canonical)).encode("utf-8")).hexdigest()
        expected_id = "ws_" + digest[:16]
        self.assertEqual(compute_workspace_id(self.project_a), expected_id)
        self.assertEqual(compute_workspace_id(spelling), expected_id)
        if os.name == "nt":
            self.assertEqual(compute_workspace_id(str(canonical).swapcase()), expected_id)
        self.assertNotEqual(compute_workspace_id(self.project_b), expected_id)

        original = self.registry.register_or_open(self.project_a)
        another_registry = WorkspaceRegistry(self.db_path)
        self.assertEqual(another_registry.get_workspace(expected_id), original)
        reopened = another_registry.register_or_open(spelling)
        self.assertIsInstance(reopened, WorkspaceRecord)
        self.assertEqual(reopened.workspace_id, expected_id)
        self.assertEqual(reopened.path, str(canonical))
        self.assertEqual(reopened.name, "Project A")
        self.assertEqual(reopened.created_at, original.created_at)
        self.assertEqual(self.registry.list_workspaces(), [reopened])

    def test_rejects_non_directories_without_creating_rows_or_lock_files(self) -> None:
        regular_file = self.root / "regular.txt"
        regular_file.write_text("not a workspace", encoding="utf-8")
        for path in (regular_file, self.root / "missing"):
            with self.subTest(path=path.name), self.assertRaises(ValueError):
                self.registry.register_or_open(path)

        self.assertEqual(self.registry.list_workspaces(), [])
        unknown_id = compute_workspace_id(self.project_a)
        self.assertIsNone(self.registry.get_workspace(unknown_id))
        with self.assertRaises(KeyError):
            self.registry.acquire_writer_lease(unknown_id)
        self.assertFalse(self.locks_dir.exists())

    def test_mru_order_and_live_availability_follow_observable_state(self) -> None:
        first = self.registry.register_or_open(self.project_a)
        second = self.registry.register_or_open(self.project_b)
        self.assertEqual(self.registry.list_workspaces(), [second, first])

        reopened = self.registry.register_or_open(self.project_a)
        self.assertGreater(reopened.last_opened_at, first.last_opened_at)
        self.assertEqual(self.registry.list_workspaces(), [reopened, second])

        self.project_b.rmdir()
        current = self.registry.list_workspaces()
        self.assertEqual([item.workspace_id for item in current], [first.workspace_id, second.workspace_id])
        self.assertFalse(current[1].available)
        self.assertEqual(self.registry.get_workspace(second.workspace_id), current[1])
        self.project_b.mkdir()
        self.assertEqual(self.registry.get_workspace(second.workspace_id), second)

    def test_concurrent_first_opens_create_one_persistent_workspace(self) -> None:
        start = threading.Barrier(4)
        fresh_db = self.db_path.with_name("fresh.sqlite3")

        def register() -> WorkspaceRecord:
            start.wait(timeout=10)
            return WorkspaceRegistry(fresh_db).register_or_open(self.project_a)

        with ThreadPoolExecutor(max_workers=4) as pool:
            records = [pool.submit(register) for _ in range(4)]
            results = [future.result(timeout=10) for future in records]

        saved, = WorkspaceRegistry(fresh_db).list_workspaces()
        self.assertEqual({row.workspace_id for row in results}, {saved.workspace_id})
        self.assertEqual({row.created_at for row in results}, {saved.created_at})
        self.assertIsNotNone(saved.last_opened_at)
        self.assertEqual(saved.last_opened_at, max(row.last_opened_at or "" for row in results))
        with closing(sqlite3.connect(fresh_db)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("wal",))

    def test_id_collision_does_not_open_or_change_a_different_workspace(self) -> None:
        claimed_id = compute_workspace_id(self.project_b)
        row = (claimed_id, "Existing workspace", str(self.project_a.resolve()), "created", "opened")
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("INSERT INTO workspaces VALUES (?, ?, ?, ?, ?)", row)
        before = self.registry.list_workspaces()

        with self.assertRaises(ValueError):
            self.registry.register_or_open(self.project_b)

        self.assertEqual(self.registry.list_workspaces(), before)

    def test_opening_another_project_preserves_active_rows_and_lease(self) -> None:
        extra_locks_dir = self.db_path.parent / "custom-locks"
        storage = SimpleNamespace(db_path=self.db_path, locks_dir=extra_locks_dir)
        registry = WorkspaceRegistry(storage)
        first = registry.register_or_open(self.project_a)

        # Observe independent, durable session/run/approval rows rather than a registry mock.
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("PRAGMA foreign_keys = ON")
            db.executescript("""
                CREATE TABLE sessions (
                    session_id TEXT PRIMARY KEY,
                    workspace_id TEXT REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
                    status TEXT
                );
                CREATE TABLE runs (
                    run_id TEXT PRIMARY KEY,
                    session_id TEXT REFERENCES sessions(session_id) ON DELETE CASCADE,
                    status TEXT
                );
                CREATE TABLE approvals (
                    approval_id TEXT PRIMARY KEY,
                    run_id TEXT REFERENCES runs(run_id) ON DELETE CASCADE,
                    status TEXT
                );
            """)
            with db:
                db.execute("INSERT INTO sessions VALUES ('session-a', ?, 'active')", (first.workspace_id,))
                db.execute("INSERT INTO runs VALUES ('run-a', 'session-a', 'waiting_approval')")
                db.execute("INSERT INTO approvals VALUES ('approval-a', 'run-a', 'pending')")

            def state() -> list[tuple]:
                return db.execute("""
                    SELECT workspace_id, session_id, sessions.status, run_id, runs.status,
                           approval_id, approvals.status
                    FROM sessions JOIN runs USING (session_id) JOIN approvals USING (run_id)
                """).fetchall()

            expected = [(first.workspace_id, "session-a", "active", "run-a", "waiting_approval",
                         "approval-a", "pending")]
            self.assertEqual(state(), expected)
            with registry.acquire_writer_lease(first.workspace_id):
                second = registry.register_or_open(self.project_b)
                with registry.acquire_writer_lease(second.workspace_id):
                    self.assertEqual(registry.get_workspace(first.workspace_id), first)
                    self.assertEqual(state(), expected)
                    with self.assertRaises(WorkspaceBusyError):
                        registry.acquire_writer_lease(first.workspace_id)
                registry.register_or_open(self.project_a)
                self.assertEqual(state(), expected)

        self.assertFalse(self.locks_dir.exists())
        self.assertEqual({path.name for path in extra_locks_dir.iterdir()}, {
            f"{first.workspace_id}.lock", f"{second.workspace_id}.lock",
        })
        self.assertEqual(list(self.project_a.iterdir()), [])
        self.assertEqual(list(self.project_b.iterdir()), [])

    def test_lease_contends_across_threads_using_resolved_lock_path(self) -> None:
        workspace_id = self.registry.register_or_open(self.project_a).workspace_id
        alias = self.locks_dir / ".." / self.locks_dir.name

        def try_lease() -> None:
            with WorkspaceWriteLease(alias, workspace_id):
                pass

        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.registry.acquire_writer_lease(workspace_id):
                blocked = pool.submit(try_lease)
                with self.assertRaises(WorkspaceBusyError):
                    blocked.result(timeout=5)
            pool.submit(try_lease).result(timeout=5)

    def test_child_process_is_blocked_then_acquires_after_release(self) -> None:
        workspace_id = self.registry.register_or_open(self.project_a).workspace_id

        def run_child() -> str:
            child = subprocess.run(
                [sys.executable, "-B", "-c", _CHILD_TRY_LEASE, str(self.locks_dir), workspace_id],
                cwd=_REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(child.returncode, 0, child.stderr)
            return child.stdout.strip()

        lock_path = self.locks_dir / f"{workspace_id}.lock"
        with self.registry.acquire_writer_lease(workspace_id):
            self.assertEqual(run_child(), "busy")
            self.assertTrue(lock_path.is_file())
            self.assertEqual(list(self.project_a.iterdir()), [])
        self.assertTrue(lock_path.is_file())
        self.assertEqual(run_child(), "acquired")
        self.assertEqual(list(self.project_a.iterdir()), [])

    def test_release_is_idempotent_and_context_releases_on_exception(self) -> None:
        workspace_id = self.registry.register_or_open(self.project_a).workspace_id
        lease = self.registry.acquire_writer_lease(workspace_id)
        self.addCleanup(lease.release)
        with self.assertRaises(WorkspaceBusyError):
            self.registry.acquire_writer_lease(workspace_id)
        lease.release()

        with self.assertRaisesRegex(RuntimeError, "body failed"):
            with self.registry.acquire_writer_lease(workspace_id):
                lease.release()  # A released lease cannot drop a later holder's lock.
                with self.assertRaises(WorkspaceBusyError):
                    self.registry.acquire_writer_lease(workspace_id)
                raise RuntimeError("body failed")
        with self.registry.acquire_writer_lease(workspace_id):
            self.assertEqual(list(self.project_a.iterdir()), [])

    def test_rejects_workspaces_that_enclose_appdata(self) -> None:
        misconfigured_locks = self.project_a / "locks"
        custom = WorkspaceRegistry(SimpleNamespace(db_path=self.db_path, locks_dir=misconfigured_locks))
        for registry, workspace in ((self.registry, self.root), (custom, self.project_a)):
            with self.subTest(path=workspace.name), self.assertRaisesRegex(ValueError, "AppData"):
                registry.register_or_open(workspace)
        self.assertEqual(self.registry.list_workspaces(), [])
        self.assertFalse(self.locks_dir.exists())
        self.assertEqual(list(self.project_a.iterdir()), [])

    def test_lease_rejects_workspace_ids_that_escape_lock_directory(self) -> None:
        for invalid_id in ("", "../escaped", "..\\escaped", str(self.project_a / "stray")):
            with self.subTest(workspace_id=invalid_id), self.assertRaises(ValueError):
                WorkspaceWriteLease(self.locks_dir, invalid_id)
        self.assertFalse(self.locks_dir.exists())
        self.assertFalse((self.db_path.parent / "escaped.lock").exists())
        self.assertEqual(list(self.project_a.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
