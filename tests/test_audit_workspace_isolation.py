"""Offline audit of Unicode workspace identities and AppData lease isolation."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from hivo.desktop.protocol import WorkspaceRecord
from hivo.desktop.workspace_registry import WorkspaceBusyError, WorkspaceRegistry


_REPO_ROOT = Path(__file__).resolve().parents[1]
_ARABIC_NAME = "مشروع عربي ١"
_CHILD_TRY_LEASES = """
import sys
from pathlib import Path
from hivo.desktop.workspace_registry import WorkspaceBusyError, WorkspaceWriteLease

for workspace_id in sys.argv[2:]:
    try:
        with WorkspaceWriteLease(Path(sys.argv[1]), workspace_id):
            print("acquired")
    except WorkspaceBusyError:
        print("busy")
"""


class WorkspaceIsolationAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = _REPO_ROOT / f"workspace-isolation-audit-{uuid4().hex}"
        self.fixture.mkdir()
        self.addCleanup(shutil.rmtree, self.fixture)
        self.workspace = self.fixture / "UPPER" / _ARABIC_NAME
        self.workspace.mkdir(parents=True)
        self.db_path = self.fixture / "AppData عربي" / "state.sqlite3"
        self.locks_dir = self.db_path.parent / "locks"

    def _try_child_leases(self, *workspace_ids: str) -> list[str]:
        child = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c", _CHILD_TRY_LEASES, str(self.locks_dir), *workspace_ids],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(child.returncode, 0, child.stderr)
        return child.stdout.splitlines()

    @unittest.skipUnless(os.name == "nt", "Windows case-insensitive path identity")
    def test_concurrent_windows_case_aliases_share_one_record_and_lease(self) -> None:
        lower = self.fixture / "upper" / _ARABIC_NAME
        self.assertTrue(self.workspace.samefile(lower))
        spellings = (self.workspace, lower) * 4
        start = threading.Barrier(len(spellings))

        def register(spelling: Path) -> WorkspaceRecord:
            start.wait(timeout=15)
            return WorkspaceRegistry(self.db_path).register_or_open(spelling)

        with ThreadPoolExecutor(max_workers=len(spellings)) as pool:
            pending = [pool.submit(register, spelling) for spelling in spellings]
            results = [future.result(timeout=30) for future in pending]

        registry = WorkspaceRegistry(self.db_path)
        (saved,) = registry.list_workspaces()
        self.assertEqual({record.workspace_id for record in results}, {saved.workspace_id})
        upper_id, lower_id = (record.workspace_id for record in results[:2])
        with registry.acquire_writer_lease(upper_id):
            with self.assertRaises(WorkspaceBusyError), registry.acquire_writer_lease(lower_id):
                pass
        with registry.acquire_writer_lease(lower_id):
            self.assertEqual(list(self.workspace.iterdir()), [])

    def test_deleted_arabic_workspace_stays_registered_but_unavailable(self) -> None:
        original = WorkspaceRegistry(self.db_path).register_or_open(self.workspace)
        self.assertIs(original.available, True)
        self.workspace.rmdir()

        registry = WorkspaceRegistry(self.db_path)
        expected = replace(original, available=False)
        self.assertEqual(registry.get_workspace(original.workspace_id), expected)
        self.assertEqual(registry.list_workspaces(), [expected])
        with self.assertRaises(ValueError):
            registry.register_or_open(self.workspace)
        self.assertFalse(self.workspace.exists())
        self.assertEqual(registry.list_workspaces(), [expected])

        self.workspace.mkdir()
        self.assertEqual(registry.get_workspace(original.workspace_id), original)
        self.assertEqual(list(self.workspace.iterdir()), [])

    def test_arabic_paths_round_trip_and_process_locks_stay_in_appdata(self) -> None:
        other = self.fixture / "SECOND" / _ARABIC_NAME
        other.mkdir(parents=True)
        registry = WorkspaceRegistry(self.db_path)
        first = registry.register_or_open(str(self.workspace))
        second = registry.register_or_open(str(other))
        self.assertNotEqual(first.workspace_id, second.workspace_id)
        self.assertEqual(first.name, _ARABIC_NAME)
        self.assertEqual(first.path, str(self.workspace.resolve()))
        self.assertIs(first.available, True)
        self.assertTrue(self.db_path.is_file())
        self.assertEqual(WorkspaceRegistry(self.db_path).get_workspace(first.workspace_id), first)

        first_lock = self.locks_dir / f"{first.workspace_id}.lock"
        second_lock = self.locks_dir / f"{second.workspace_id}.lock"
        with registry.acquire_writer_lease(first.workspace_id) as held:
            self.assertEqual(held.lock_path, first_lock)
            self.assertTrue(first_lock.is_file())
            self.assertEqual(self._try_child_leases(first.workspace_id, second.workspace_id), ["busy", "acquired"])
            self.assertEqual(list(self.workspace.iterdir()), [])
            self.assertEqual(list(other.iterdir()), [])

        self.assertEqual(self._try_child_leases(first.workspace_id), ["acquired"])
        self.assertTrue(second_lock.is_file())
        self.assertCountEqual(self.locks_dir.iterdir(), [first_lock, second_lock])
        self.assertEqual(list(self.workspace.iterdir()), [])
        self.assertEqual(list(other.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
