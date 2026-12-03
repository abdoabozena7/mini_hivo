"""Offline functional checks for the desktop SQLite store."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from hivo.desktop.protocol import ApprovalRequestRecord, ProjectMemoryEntry
from hivo.desktop.storage import (
    CURRENT_SCHEMA_VERSION,
    MIGRATIONS,
    CheckpointRecord,
    DesktopStorage,
    ProviderSettings,
    StorageMigrationError,
    TurnResult,
    default_app_data_dir,
)

_ROOT = Path(__file__).resolve().parents[1]
_CREATED = "2026-12-02T18:00:00Z"
_UPDATED = "2026-12-02T19:00:00Z"


class DesktopStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix=".desktop-storage-", dir=_ROOT)))
        self.app_data = self.root / "tmp_app_data"
        self.db_path = self.app_data / "state.sqlite3"
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()

    def _store_with_session(self) -> DesktopStorage:
        store = self.enterContext(DesktopStorage(self.db_path))
        store.upsert_workspace("w", "Workspace", self.workspace, created_at=_CREATED)
        store.upsert_session("s", "w", "Chat", created_at=_CREATED, updated_at=_CREATED)
        return store

    def _write_v1_fixture(self, *, overlapping_workspace: bool = False, duplicate_trigger: bool = False) -> None:
        self.app_data.mkdir()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            for sql in MIGRATIONS[1]:
                db.execute(sql)
            path = self.root if overlapping_workspace else self.workspace
            db.execute("INSERT INTO workspaces VALUES ('w', 'Existing', ?, ?, NULL)", (str(path), _CREATED))
            db.execute(
                """INSERT INTO sessions (session_id, workspace_id, title, mode, approval_policy, status, created_at,
                                         updated_at) VALUES ('s', 'w', 'Existing chat', 'auto', 'auto_safe', 'idle', ?, ?)""",
                (_CREATED, _CREATED),
            )
            db.execute(
                """INSERT INTO events VALUES ('e', 'w', 's', NULL, 1, 'run.status', ?, '{"status":"idle"}')""",
                (_CREATED,),
            )
            db.execute(
                """INSERT INTO project_memory VALUES ('m', 'w', 'decision', 'Preexisting', 'legacy sentinel', 'user',
                                                      NULL, NULL, 1, 0, ?, ?)""",
                (_CREATED, _CREATED),
            )
            if duplicate_trigger:
                db.execute(
                    """CREATE TRIGGER project_memory_fts_update AFTER UPDATE ON project_memory BEGIN SELECT 1; END""",
                )
            db.execute("PRAGMA user_version = 1")
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'project_memory_fts'").fetchone())

    def test_default_paths_and_workspace_isolation_with_real_wal_files(self) -> None:
        fake_home = self.root / "home"
        fake_local = self.root / "local"
        with patch.dict(os.environ, {}, clear=True), patch("hivo.desktop.storage.Path.home", return_value=fake_home):
            with patch("hivo.desktop.storage.sys.platform", "win32"):
                self.assertEqual(default_app_data_dir(), fake_home / "AppData" / "Local" / "MiniHivoDesktop")
                with patch.dict(os.environ, LOCALAPPDATA=str(fake_local)):
                    self.assertEqual(default_app_data_dir(), fake_local / "MiniHivoDesktop")
            with patch("hivo.desktop.storage.sys.platform", "linux"):
                self.assertEqual(default_app_data_dir(), fake_home / ".local" / "share" / "mini-hivo-desktop")
            with patch.dict(os.environ, HIVO_APP_DATA_DIR="relative-data"):
                with self.assertRaisesRegex(ValueError, "absolute"):
                    default_app_data_dir()
        self.assertFalse(fake_home.exists())
        self.assertFalse(fake_local.exists())

        sentinel = self.workspace / "existing.txt"
        sentinel.write_bytes(b"workspace bytes\n")
        before = {p.relative_to(self.root) for p in self.root.rglob("*")}
        original_cwd = Path.cwd()
        try:
            os.chdir(self.workspace)
            with patch.dict(os.environ, HIVO_APP_DATA_DIR=str(self.app_data)), DesktopStorage() as store:
                self.assertEqual(store.db_path, self.db_path)
                self.assertTrue(store.upsert_workspace("w", "Workspace", self.workspace).available)
                with self.assertRaisesRegex(ValueError, "inside a workspace"):
                    store.upsert_workspace("enclosing", "Enclosing", self.root)
                self.assertIsNone(store.get_workspace("enclosing"))
                expected = {"journal_mode": "wal", "synchronous": 1, "busy_timeout": 10000, "foreign_keys": 1}
                with store.write_transaction() as db:
                    self.assertEqual({name: db.execute(f"PRAGMA {name}").fetchone()[0] for name in expected}, expected)
                files = {p.name for p in self.app_data.iterdir()}
                self.assertEqual(files, {"state.sqlite3", "state.sqlite3-wal", "state.sqlite3-shm"})
                self.assertEqual({p.relative_to(self.root) for p in self.root.rglob("*")
                                  if not p.is_relative_to(self.app_data)}, before)
        finally:
            os.chdir(original_cwd)
        self.assertEqual(sentinel.read_bytes(), b"workspace bytes\n")
        self.assertEqual({p.name for p in self.app_data.iterdir()}, {"state.sqlite3"})

    def test_migrates_v1_preserving_data_and_backfilling_fts(self) -> None:
        self._write_v1_fixture()
        with DesktopStorage(self.db_path) as store:
            self.assertEqual(store.get_session("s").title, "Existing chat")
            legacy, = store.search_project_memory("w", "sentinel")
            self.assertEqual((legacy.memory_id, legacy.created_at, legacy.verified), ("m", _CREATED, True))
            self.assertEqual(store.search_project_memory("unknown", "sentinel"), [])
            self.assertEqual(store.append_event("w", "s", None, "run.status", {"status": "running"}).seq, 2)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], CURRENT_SCHEMA_VERSION)
            self.assertEqual(db.execute("SELECT event_id, payload_json FROM events WHERE seq = 1").fetchone(),
                             ("e", '{"status":"idle"}'))
            self.assertEqual([row[2] for row in db.execute("PRAGMA index_info(events_session_seq)")], ["session_id", "seq"])
        with DesktopStorage(self.db_path) as reopened:
            self.assertEqual(reopened.search_project_memory("w", "legacy"), [legacy])
            self.assertEqual([e.seq for e in reopened.list_events_after("s", 0)], [1, 2])

    def test_failed_upgrade_rolls_back_ddl_and_version(self) -> None:
        self._write_v1_fixture(duplicate_trigger=True)
        before = self.db_path.read_bytes()
        with self.assertRaisesRegex(StorageMigrationError, "already exists"):
            DesktopStorage(self.db_path)
        self.assertEqual(self.db_path.read_bytes(), before)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (1,))
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'project_memory_fts'").fetchone())
            self.assertEqual(db.execute("SELECT content FROM project_memory").fetchone(), ("legacy sentinel",))
        self.assertEqual({p.name for p in self.app_data.iterdir()}, {"state.sqlite3"})

    def test_refuses_future_corrupted_and_unversioned_databases_without_writes(self) -> None:
        self.app_data.mkdir()
        for name, version, expected in (
            ("future", CURRENT_SCHEMA_VERSION + 1, "Unsupported database schema version"),
            ("unversioned", 0, "unversioned database"),
            ("incomplete", CURRENT_SCHEMA_VERSION, "missing table"),
            ("damaged", None, "not a database"),
        ):
            with self.subTest(case=name):
                path = self.app_data / f"{name}.sqlite3"
                if version is None:
                    path.write_bytes(b"invalid sqlite contents")
                else:
                    with closing(sqlite3.connect(path)) as db, db:
                        db.execute("CREATE TABLE original (data TEXT)")
                        db.execute("INSERT INTO original VALUES ('do not clobber')")
                        db.execute(f"PRAGMA user_version = {version}")
                before = path.read_bytes()
                with self.assertRaisesRegex(StorageMigrationError, expected):
                    DesktopStorage(path)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(list(self.app_data.glob(f"{name}.sqlite3-*")), [])

    def test_open_refuses_db_inside_an_existing_workspace(self) -> None:
        self._write_v1_fixture(overlapping_workspace=True)
        before = self.db_path.read_bytes()
        with self.assertRaisesRegex(StorageMigrationError, "inside a workspace"):
            DesktopStorage(self.db_path)
        self.assertEqual(self.db_path.read_bytes(), before)
        self.assertEqual({p.name for p in self.app_data.iterdir()}, {"state.sqlite3"})


    def test_sixteen_threads_allocate_contiguous_events_across_connections(self) -> None:
        store = self._store_with_session()
        secondary = self.enterContext(DesktopStorage(self.db_path))
        store.upsert_session("other", "w", "Other session")
        self.assertEqual(store.append_event("w", "other", None, "run.status", {}).seq, 1)
        barrier = threading.Barrier(16, timeout=10)

        def write_events(worker: int) -> list[int]:
            client = secondary if worker % 2 else store
            barrier.wait()
            seqs = []
            for i in range(12):
                event = client.append_event("w", "s", None, "message.created", {"worker": worker, "i": i})
                seqs.append(event.seq)
                self.assertIn(event, client.list_events_after("s", event.seq - 1))
            return seqs

        with ThreadPoolExecutor(max_workers=16) as pool:
            assigned = [seq for seqs in pool.map(write_events, range(16)) for seq in seqs]
        expected = list(range(1, 16 * 12 + 1))
        self.assertEqual(sorted(assigned), expected)
        events = secondary.list_events_after("s", 0)
        self.assertEqual([evt.seq for evt in events], expected)
        self.assertEqual({(evt.payload["worker"], evt.payload["i"]) for evt in events},
                         {(worker, i) for worker in range(16) for i in range(12)})
        self.assertEqual(secondary.list_events_after("s", expected[-1] - 1), events[-1:])
        self.assertEqual(store.list_events_after("s", expected[-1]), [])
        self.assertEqual(len(store.list_events_after("other", 0)), 1)

    def test_concurrent_turn_retries_and_rollback_on_message_failure(self) -> None:
        store = self._store_with_session()
        secondary = self.enterContext(DesktopStorage(self.db_path))
        barrier = threading.Barrier(8, timeout=10)

        def submit(worker: int) -> TurnResult:
            barrier.wait()
            client = secondary if worker % 2 else store
            return client.append_user_message_and_create_run("w", "s", "c", "Original prompt", "inspect", "plan_approval")

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(submit, range(8)))
        first, = [result for result in results if result.created]
        self.assertTrue(all(result.message == first.message and result.run == first.run for result in results))
        self.assertEqual(first.message.run_id, first.run.run_id)
        replay = store.append_user_message_and_create_run("w", "s", "c", "Do not replace", run_id="different")
        self.assertEqual(replay, replace(first, created=False))
        self.assertEqual(store.get_session("s").active_run_id, first.run.run_id)
        with self.assertRaises(sqlite3.IntegrityError):
            store.append_user_message_and_create_run("w", "s", "new", "Fails on message", message_id=first.message.message_id)
        with self.assertRaisesRegex(ValueError, "must not be blank"):
            store.append_user_message_and_create_run("w", "s", " ", "Not a valid client ID")
        self.assertEqual(store.list_messages("s"), [first.message])
        self.assertEqual(store.list_runs("s"), [first.run])
        store.upsert_session("other", "w", "Separate session")
        other = store.append_user_message_and_create_run("w", "other", "c", "Same ID, different session")
        self.assertTrue(other.created)
        self.assertNotEqual(other.run.run_id, first.run.run_id)

    def test_nested_transactions_roll_back_changes_and_release_sequences(self) -> None:
        store = self._store_with_session()
        with self.assertRaisesRegex(ValueError, "abort outer"):
            with store.write_transaction():
                store.append_event("w", "s", None, "run.status", {"uncommitted": True})
                self.assertEqual(len(store.list_events_after("s", 0)), 1)
                raise ValueError("abort outer")
        self.assertEqual(store.list_events_after("s", 0), [])
        with self.assertRaisesRegex(ValueError, "must not be persisted"):
            store.append_event("w", "s", None, "message.delta", {"delta": "transient"})
        with store.write_transaction():
            first = store.append_event("w", "s", None, "run.status", {}, event_id="once")
            with self.assertRaises(sqlite3.IntegrityError):
                store.append_event("w", "s", None, "run.status", {}, event_id="once")
            second = store.append_event("w", "s", None, "run.status", {"retained": True})
        self.assertEqual([first.seq, second.seq], [1, 2])
        with DesktopStorage(self.db_path) as reopened:
            self.assertEqual(reopened.list_events_after("s", 0), [first, second])

    def test_foreign_keys_reject_cross_workspace_sessions_and_wrong_approval_run(self) -> None:
        store = self._store_with_session()
        store.upsert_workspace("other", "Other", self.root / "other")
        store.upsert_session("other-s", "other", "Other chat")
        turn = store.append_user_message_and_create_run("w", "s", "c", "Prompt")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "FOREIGN KEY"):
            store.upsert_session("orphan", "missing", "No workspace")
        with self.assertRaises(sqlite3.IntegrityError):
            store.append_user_message_and_create_run("other", "s", "c", "Wrong workspace on retry")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "FOREIGN KEY"):
            store.append_user_message_and_create_run("other", "s", "new", "Wrong workspace for a fresh request")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "FOREIGN KEY"):
            store.append_event("other", "s", None, "run.status", {})
        approval = ApprovalRequestRecord("a", "other", "other-s", turn.run.run_id, "plan", "Request", (), None,
                                         None, None, "pending", None, _CREATED, None)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "FOREIGN KEY"):
            store.save_approval(approval)
        self.assertEqual(store.list_sessions("missing"), [])
        self.assertEqual(store.list_approvals("other-s"), [])
        self.assertEqual(store.list_events_after("s", 0), [])
        with store.write_transaction() as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_workspace_session_and_run_state_round_trip(self) -> None:
        store = self._store_with_session()
        old = store.get_workspace("w")
        updated = store.upsert_workspace("w", "Renamed", self.workspace, created_at=_UPDATED, last_opened_at=_UPDATED)
        self.assertEqual(updated.created_at, old.created_at)
        self.assertEqual(store.get_workspace_by_path(self.workspace), updated)
        self.assertEqual(store.list_workspaces(), [updated])
        with self.assertRaises(sqlite3.IntegrityError):
            store.upsert_workspace("duplicate", "Duplicate", self.workspace)
        session = store.upsert_session("s", "w", "Renamed chat", pinned=True, archived=True, created_at=_UPDATED)
        self.assertEqual((session.created_at, session.title, session.pinned, session.archived),
                         (_CREATED, "Renamed chat", True, True))
        self.assertEqual(store.list_sessions("w"), [session])

        first = store.append_user_message_and_create_run("w", "s", "c1", "Create a cue")
        second = store.append_user_message_and_create_run("w", "s", "c2", "Create another cue")
        store.save_run_state(first.run.run_id, status="cancelled")
        self.assertEqual(store.get_session("s").active_run_id, second.run.run_id)
        self.assertEqual(store.get_session("s").status, "running")
        assistant = store.append_assistant_message("w", "s", "Done \u2713", run_id=second.run.run_id,
                                                   token_usage={"input": 4, "output": 2})
        plan = {"steps": [{"id": "check", "done": True}]}
        diff = [{"path": "cue.txt", "change": "create"}]
        checks = {"test": "passed"}
        run = store.save_run_state(second.run.run_id, status="completed", plan=plan, final_diff=diff,
                                   verification=checks, error_detail="clear this", finished_at=_UPDATED)
        run = store.save_run_state(run.run_id, stopping_boundary="verified", error_detail=None)
        with self.assertRaises(KeyError):
            store.save_run_state("missing", status="failed")
        self.assertEqual((run.plan, run.final_diff, run.verification, run.finished_at), (plan, diff, checks, _UPDATED))
        self.assertEqual((run.stopping_boundary, run.error_detail), ("verified", None))
        self.assertIsNone(store.get_session("s").active_run_id)
        self.assertEqual(store.get_session("s").status, "completed")
        store.close()
        with DesktopStorage(self.db_path) as reopened:
            self.assertEqual(reopened.get_run(run.run_id), run)
            self.assertEqual(reopened.list_messages("s"), [first.message, second.message, assistant])
            self.assertIsNone(reopened.get_run("missing"))

    def test_approval_decisions_and_checkpoint_snapshots_are_not_replaced(self) -> None:
        store = self._store_with_session()
        turn = store.append_user_message_and_create_run("w", "s", "c", "Prompt")
        run_id = turn.run.run_id
        pending = ApprovalRequestRecord("a", "w", "s", run_id, "plan", "Apply plan", ("cue.txt",), None,
                                        "plan hash", "workspace hash", "pending", None, _CREATED, None)
        store.save_approval(pending)
        self.assertEqual(store.get_approval("a"), pending)
        with self.assertRaises(sqlite3.IntegrityError):
            store.save_approval(replace(pending, target_files=("unapproved.txt",)))
        result = store.resolve_approval("a", "approved", "user", decided_at=_UPDATED)
        self.assertEqual(result, replace(pending, status="approved", decided_by="user", decided_at=_UPDATED))
        self.assertIsNone(store.resolve_approval("a", "rejected", "user"))
        self.assertEqual(store.list_approvals("s", run_id=run_id), [result])
        self.assertEqual(store.list_approvals("s", run_id="wrong"), [])

        saved = CheckpointRecord("cp", "w", "s", run_id, "Before plan", "workspace hash",
                                 {"files": {"cue.txt": {"exists": False}}}, _CREATED)
        store.save_checkpoint(saved)
        with self.assertRaises(sqlite3.IntegrityError):
            store.save_checkpoint(replace(saved, manifest={}))
        self.assertEqual(store.get_checkpoint("cp"), saved)
        self.assertEqual(store.list_checkpoints("s"), [saved])
        self.assertEqual(store.list_checkpoints("unknown"), [])

    def test_fts_stays_in_sync_on_insert_update_and_delete(self) -> None:
        store = self._store_with_session()
        store.upsert_workspace("other", "Other", self.root / "other")
        entry = ProjectMemoryEntry("m", "w", "note", "Index title", "oldterm", "manual", None, None,
                                   False, False, _CREATED, _CREATED)
        store.upsert_project_memory(entry)
        store.upsert_project_memory(replace(entry, workspace_id="other", memory_id="other-m"))
        self.assertEqual(store.search_project_memory("w", "oldterm"), [entry])
        updated = store.upsert_project_memory(replace(entry, title="Updated", content="newterm", updated_at=_UPDATED))
        self.assertEqual(store.search_project_memory("w", "oldterm OR Index"), [])
        self.assertEqual(store.search_project_memory("w", "updated AND newterm"), [updated])
        self.assertFalse(store.delete_project_memory("other", "m"))
        with store.write_transaction() as db:
            db.execute("DELETE FROM project_memory WHERE memory_id = 'm'")
        self.assertEqual(store.search_project_memory("w", "newterm"), [])
        self.assertEqual([hit.memory_id for hit in store.search_project_memory("other", "oldterm")], ["other-m"])

    def test_settings_store_the_environment_name_without_resolving_its_value(self) -> None:
        fake_secret = "fixture-value-for-env-not-database"
        profile = ProviderSettings("default", "provider", "https://example.invalid", "model-a", "FIXTURE_API_KEY",
                                   "worker-a", "http://localhost:11434", _CREATED)
        with patch.dict(os.environ, FIXTURE_API_KEY=fake_secret), DesktopStorage(self.db_path) as store:
            self.assertIsNone(store.get_provider_settings())
            store.save_provider_settings(profile)
            with self.assertRaisesRegex(ValueError, "environment variable name"):
                store.save_provider_settings(replace(profile, orchestrator_api_key_env=fake_secret))
            self.assertEqual(store.get_provider_settings(), profile)
            updated = replace(profile, worker_model="worker-b", updated_at=_UPDATED)
            store.save_provider_settings(updated)
        with DesktopStorage(self.db_path) as reopened:
            self.assertEqual(reopened.get_provider_settings(), updated)
            self.assertIsNone(reopened.get_provider_settings("absent"))
        self.assertNotIn(fake_secret.encode("ascii"), self.db_path.read_bytes())


if __name__ == "__main__":
    unittest.main()
