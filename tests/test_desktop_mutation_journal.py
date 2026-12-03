"""Offline filesystem, SQLite, and process-exit tests for desktop recovery."""

from __future__ import annotations

from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from hivo.desktop.mutation_journal import (
    AppDataCheckpointManager,
    MutationJournal,
    ReconciliationReport,
    SimulatedMutationCrash,
    UnsafeWorkspacePathError,
    UserEditProtectedError,
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class DesktopMutationJournalTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory(dir=".", prefix=".desktop-journal-test-")
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name).resolve()
        self.workspace = self.scratch / "workspace"
        self.workspace.mkdir()
        self.sqlite_path = self.scratch / "AppData" / "state.sqlite3"
        self.checkpoints_dir = self.scratch / "AppData" / "checkpoints"
        self.journal = MutationJournal(self.sqlite_path)
        self.checkpoints = AppDataCheckpointManager(self.checkpoints_dir)

    def _begin(self, rel_path: str, data: bytes | None, workspace_id: str = "workspace") -> str:
        return self.journal.begin_mutation(
            workspace_id, "session", "run", "step", self.workspace, rel_path, data,
        )

    def _row(self, mutation_id: str) -> sqlite3.Row:
        with closing(sqlite3.connect(self.sqlite_path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT * FROM mutation_journal WHERE journal_id = ?", (mutation_id,),
            ).fetchone()
        self.assertIsNotNone(row)
        return row

    def _reconcile(self) -> list[ReconciliationReport]:
        return MutationJournal(self.sqlite_path).reconcile_interrupted_mutations("workspace", self.workspace)

    def test_pending_preimage_is_durable_before_disk_changes_and_commit_checks_payload(self) -> None:
        target = self.workspace / "file.bin"
        before, after = b"before\r\n\xff", b"after\x00\x80"
        target.write_bytes(before)
        mutation_id = self._begin("file.bin", after)

        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(set(self.workspace.iterdir()), {target})
        row = self._row(mutation_id)
        self.assertEqual(
            tuple(row[key] for key in ("workspace_id", "session_id", "run_id", "step_id", "rel_path")),
            ("workspace", "session", "run", "step", "file.bin"),
        )
        self.assertEqual((row["status"], row["pre_exists"], row["backup_blob"]), ("pending", 1, before))
        self.assertEqual((row["pre_sha256"], row["expected_post_sha256"]), (_sha(before), _sha(after)))
        with closing(sqlite3.connect(self.sqlite_path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        with self.assertRaises(ValueError):
            self.journal.apply_and_commit(mutation_id, self.workspace, b"other bytes")
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(self._row(mutation_id)["status"], "pending")

        MutationJournal(self.sqlite_path).apply_and_commit(mutation_id, self.workspace, after)
        self.assertEqual(target.read_bytes(), after)
        self.assertEqual(self._row(mutation_id)["status"], "committed")
        self.assertEqual(set(self.workspace.iterdir()), {target})
        self.assertEqual(self._reconcile(), [])

    def test_journal_shares_an_initialized_desktop_storage_database(self) -> None:
        from hivo.desktop.storage import DesktopStorage

        with DesktopStorage(self.sqlite_path) as storage:
            storage.upsert_workspace("workspace", "fixture", self.workspace)
            with self.assertRaises(sqlite3.IntegrityError):
                self._begin("unregistered.txt", b"unknown", "unregistered")
            self.assertFalse((self.workspace / "unregistered.txt").exists())
            mutation_id = self._begin("registered.txt", b"staged")
        report, = self._reconcile()
        self.assertEqual((report.mutation_id, report.status), (mutation_id, "aborted_clean"))
        with DesktopStorage(self.sqlite_path) as reopened:
            self.assertEqual(reopened.get_workspace("workspace").path, str(self.workspace))
        self.assertFalse((self.workspace / "registered.txt").exists())

    def test_case_a_unapplied_pending_creates_and_updates_are_aborted(self) -> None:
        target = self.workspace / "original.txt"
        target.write_bytes(b"original")
        original_mtime = target.stat().st_mtime_ns
        update_id = self._begin("original.txt", b"unexpected")
        create_id = self._begin(r"new\child.txt", b"")
        other_id = self._begin("other.txt", b"other", "other-workspace")
        created = self._row(create_id)
        self.assertEqual((created["pre_exists"], created["pre_sha256"], created["backup_blob"]), (0, None, None))
        self.assertEqual(created["expected_post_sha256"], _sha(b""))

        reports = {r.mutation_id: r for r in self._reconcile()}
        self.assertEqual(reports.keys(), {update_id, create_id})
        for mutation_id, report in reports.items():
            self.assertEqual(report.status, "aborted_clean")
            self.assertFalse(report.conflict)
            self.assertEqual(self._row(mutation_id)["status"], "aborted_clean")
        self.assertEqual(target.read_bytes(), b"original")
        self.assertEqual(target.stat().st_mtime_ns, original_mtime)
        self.assertFalse((self.workspace / "new").exists())
        self.assertEqual(self._row(other_id)["status"], "pending")
        self.assertEqual(self._reconcile(), [])

    def test_case_b_landed_create_and_delete_are_preserved_but_unverified(self) -> None:
        deleted = self.workspace / "delete.bin"
        deleted.write_bytes(b"delete me")
        delete_id = self._begin("delete.bin", None)
        create_id = self._begin("new/data.bin", b"")
        for mutation_id, data in [(delete_id, None), (create_id, b"")]:
            with self.assertRaises(SimulatedMutationCrash):
                self.journal.apply_and_commit(
                    mutation_id, self.workspace, data, crash_after_disk_write_before_commit=True,
                )
            self.assertEqual(self._row(mutation_id)["status"], "pending")
        self.assertFalse(deleted.exists())
        created = self.workspace / "new" / "data.bin"
        self.assertEqual(created.read_bytes(), b"")
        before_mtime = created.stat().st_mtime_ns

        reports = {r.mutation_id: r for r in self._reconcile()}
        self.assertEqual(reports.keys(), {delete_id, create_id})
        for mutation_id, expected in [(delete_id, None), (create_id, _sha(b""))]:
            report = reports[mutation_id]
            self.assertEqual(report.status, "recovered_unverified_write")
            self.assertFalse(report.conflict)
            self.assertEqual(report.disk_sha256, expected)
            self.assertEqual(self._row(mutation_id)["status"], "recovered_unverified_write")
        self.assertFalse(deleted.exists())
        self.assertEqual(created.read_bytes(), b"")
        self.assertEqual(created.stat().st_mtime_ns, before_mtime)
        self.assertEqual(self._reconcile(), [])

    def test_case_c_real_process_exit_preserves_external_user_bytes(self) -> None:
        target = self.workspace / "conflict.bin"
        target.write_bytes(b"original")
        child = subprocess.run(
            [sys.executable, "-c", """
import os
import sys
from hivo.desktop import mutation_journal as module

journal = module.MutationJournal(sys.argv[1])
root = sys.argv[2]
data = b"agent output"
mutation_id = journal.begin_mutation("workspace", "session", "run", "step", root, "conflict.bin", data)
module._simulate_crash = lambda: os._exit(73)
journal.apply_and_commit(mutation_id, root, data, crash_after_disk_write_before_commit=True)
""", str(self.sqlite_path), str(self.workspace)],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30,
        )
        self.assertEqual(child.returncode, 73, child.stderr.decode(errors="replace"))
        self.assertEqual(target.read_bytes(), b"agent output")
        user_bytes = b"external\x00\xff\r\nedit\x80"
        target.write_bytes(user_bytes)
        user_mtime = target.stat().st_mtime_ns

        report, = self._reconcile()
        self.assertEqual(report.rel_path, "conflict.bin")
        self.assertEqual(report.status, "conflict_user_modified")
        self.assertTrue(report.conflict)
        self.assertTrue(report.preserved_user_edit)
        self.assertEqual(report.disk_sha256, _sha(user_bytes))
        row = self._row(report.mutation_id)
        self.assertEqual(row["status"], "conflict_user_modified")
        self.assertEqual(row["conflict_detail"], report.detail)
        self.assertEqual(row["backup_blob"], b"original")
        self.assertEqual(row["expected_post_sha256"], _sha(b"agent output"))
        self.assertEqual(target.read_bytes(), user_bytes)
        self.assertEqual(target.stat().st_mtime_ns, user_mtime)
        self.assertEqual(set(self.workspace.iterdir()), {target})
        self.assertEqual(self._reconcile(), [])

    def test_disk_verification_failure_never_commits(self) -> None:
        target = self.workspace / "file.bin"
        target.write_bytes(b"before")
        mutation_id = self._begin("file.bin", b"after")
        # Simulate a filesystem write that returns successfully without landing.
        with patch("hivo.desktop.mutation_journal.os.replace", return_value=None):
            with self.assertRaises(OSError):
                self.journal.apply_and_commit(mutation_id, self.workspace, b"after")
        self.assertEqual(target.read_bytes(), b"before")
        self.assertEqual(set(self.workspace.iterdir()), {target})
        self.assertEqual(self._row(mutation_id)["status"], "pending")

    def test_an_existing_pending_write_excludes_other_staged_writes_to_the_same_path(self) -> None:
        mutation_id = self._begin("file.txt", b"first agent")
        with self.assertRaisesRegex(ValueError, "pending mutation already exists"):
            self._begin("./file.txt", b"second agent", "other-workspace")
        self.assertFalse((self.workspace / "file.txt").exists())
        self.assertEqual(self._row(mutation_id)["status"], "pending")
        self.journal.apply_and_commit(mutation_id, self.workspace, b"first agent")
        replacement_id = self._begin("file.txt", b"second agent", "other-workspace")
        self.assertEqual(self._row(replacement_id)["backup_blob"], b"first agent")

    def test_a_staged_write_cannot_overwrite_a_newer_external_edit(self) -> None:
        target = self.workspace / "file.txt"
        target.write_bytes(b"before")
        mutation_id = self._begin("file.txt", b"agent")
        target.write_bytes(b"user")
        with self.assertRaises(UserEditProtectedError):
            self.journal.apply_and_commit(mutation_id, self.workspace, b"agent")
        self.assertEqual(self._row(mutation_id)["status"], "pending")
        report, = self._reconcile()
        self.assertTrue(report.preserved_user_edit)
        self.assertEqual(target.read_bytes(), b"user")

    def test_path_escapes_and_env_variants_are_rejected_without_backing_up_bytes(self) -> None:
        outside = self.scratch / "outside.bin"
        outside.write_bytes(b"outside")
        secret = self.workspace / ".env"
        secret.write_bytes(b"fixture only")
        for path in (
            "../outside.bin", r"..\outside.bin", "nested/../file.bin", str(outside),
            r"C:drive-relative", r"C:\absolute.bin", r"\\machine\share\file", "", ".",
            ".env", ".ENV.", "nested/.EnV.local", ".env:stream", "file.txt:stream",
        ):
            with self.subTest(path=path):
                with self.assertRaises(UnsafeWorkspacePathError):
                    self._begin(path, b"must not write")
                with self.assertRaises(UnsafeWorkspacePathError):
                    self.checkpoints.create_checkpoint(self.workspace, [path])
        self.assertEqual(outside.read_bytes(), b"outside")
        self.assertEqual(secret.read_bytes(), b"fixture only")
        self.assertFalse(self.sqlite_path.exists())
        self.assertFalse(self.checkpoints_dir.exists())

    def test_secret_key_and_credential_files_are_rejected_but_env_templates_allowed(self) -> None:
        for path in (
            "deploy.pem", "nested/Server.KEY", "cert.pfx", "cert.p12", "id_rsa", ".ssh/id_ed25519",
            ".netrc", ".npmrc", ".pypirc", ".git-credentials", "nested/ID_RSA",
        ):
            with self.subTest(path=path):
                with self.assertRaises(UnsafeWorkspacePathError):
                    self._begin(path, b"must not write")
                with self.assertRaises(UnsafeWorkspacePathError):
                    self.checkpoints.create_checkpoint(self.workspace, [path])
        for path in (".env.example", "nested/.env.sample", ".env.template"):
            with self.subTest(path=path):
                self._begin(path, b"KEY=\n")

    def test_a_link_escape_is_refused_even_when_swapped_in_after_staging(self) -> None:
        outside = self.scratch / "outside"
        outside.mkdir()
        (outside / "data.bin").write_bytes(b"outside")
        inside = self.workspace / "inside"
        inside.mkdir()
        (inside / "data.bin").write_bytes(b"inside")
        mutation_id = self._begin("inside/data.bin", b"agent")
        checkpoint_id = self.checkpoints.create_checkpoint(self.workspace, ["inside/data.bin"])
        inside.rename(self.workspace / "moved")
        try:
            inside.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            if sys.platform != "win32" or exc.winerror != 1314:
                self.skipTest(f"Directory symlinks unavailable: {exc}")
            # Directory junctions exercise Windows reparse points without the symlink privilege.
            from _winapi import CreateJunction

            CreateJunction(str(outside), str(inside))

        with self.assertRaises(UnsafeWorkspacePathError):
            self._begin("inside/data.bin", b"agent")
        with self.assertRaises(UnsafeWorkspacePathError):
            self.journal.apply_and_commit(mutation_id, self.workspace, b"agent")
        with self.assertRaises(UnsafeWorkspacePathError):
            self.checkpoints.rollback_to_checkpoint(
                checkpoint_id, self.workspace, {}, force_overwrite_user_edits=True,
            )
        report, = self._reconcile()
        self.assertTrue(report.conflict)
        self.assertTrue(report.preserved_user_edit)
        self.assertEqual((outside / "data.bin").read_bytes(), b"outside")
        self.assertEqual((self.workspace / "moved" / "data.bin").read_bytes(), b"inside")

    def test_storage_locations_inside_the_workspace_are_rejected_before_creation(self) -> None:
        inside = self.workspace / "not-appdata"
        with self.assertRaises(UnsafeWorkspacePathError):
            MutationJournal(inside / "db.sqlite3").begin_mutation(
                "workspace", "session", "run", "step", self.workspace, "file.txt", b"data",
            )
        with self.assertRaises(UnsafeWorkspacePathError):
            AppDataCheckpointManager(inside).create_checkpoint(self.workspace, ["file.txt"])
        self.assertEqual(list(self.workspace.iterdir()), [])

    def test_rollback_preflights_every_path_and_requires_explicit_force_for_user_edits(self) -> None:
        safe = self.workspace / "a-safe.bin"
        changed = self.workspace / "z-user.bin"
        baseline = b"shared checkpoint bytes\x00\xff"
        safe.write_bytes(baseline)
        changed.write_bytes(baseline)
        checkpoint_id = self.checkpoints.create_checkpoint(self.workspace, [safe.name, changed.name])
        self.assertEqual(set(self.workspace.iterdir()), {safe, changed})
        blobs = list((self.checkpoints_dir / "blobs").iterdir())
        self.assertEqual([p.name for p in blobs], [_sha(baseline)])
        self.assertEqual(blobs[0].read_bytes(), baseline)
        reopened = AppDataCheckpointManager(self.checkpoints_dir)
        safe.write_bytes(b"agent a")
        changed.write_bytes(b"external edit\xff\x00")
        post_hashes = {safe.name: _sha(b"agent a"), changed.name: _sha(b"agent z")}
        unrelated = self.workspace / "untracked.bin"
        unrelated.write_bytes(b"outside checkpoint scope")

        with self.assertRaises(UserEditProtectedError) as error:
            reopened.rollback_to_checkpoint(checkpoint_id, self.workspace, post_hashes)
        self.assertEqual(error.exception.paths, (changed.name,))
        self.assertEqual(safe.read_bytes(), b"agent a")
        self.assertEqual(changed.read_bytes(), b"external edit\xff\x00")

        reopened.rollback_to_checkpoint(checkpoint_id, self.workspace, post_hashes, force_overwrite_user_edits=True)
        self.assertEqual(safe.read_bytes(), baseline)
        self.assertEqual(changed.read_bytes(), baseline)
        self.assertEqual(unrelated.read_bytes(), b"outside checkpoint scope")
        self.assertEqual(set(self.workspace.iterdir()), {safe, changed, unrelated})

    def test_corrupt_checkpoint_blob_is_refused_before_any_file_is_restored(self) -> None:
        good = self.workspace / "a-good.bin"
        corrupt = self.workspace / "z-corrupt.bin"
        good.write_bytes(b"good baseline")
        corrupt.write_bytes(b"other baseline")
        checkpoint_id = self.checkpoints.create_checkpoint(self.workspace, [good.name, corrupt.name])
        (self.checkpoints_dir / "blobs" / _sha(b"other baseline")).write_bytes(b"corrupt payload")
        good.write_bytes(b"agent a")
        corrupt.write_bytes(b"agent z")
        agent_hashes = {good.name: _sha(b"agent a"), corrupt.name: _sha(b"agent z")}
        with self.assertRaisesRegex(ValueError, "blob is corrupt"):
            self.checkpoints.rollback_to_checkpoint(checkpoint_id, self.workspace, agent_hashes)
        self.assertEqual(good.read_bytes(), b"agent a")
        self.assertEqual(corrupt.read_bytes(), b"agent z")

    def test_rollback_distinguishes_recorded_agent_deletion_from_unknown_deletion(self) -> None:
        gone = self.workspace / "gone.bin"
        created = self.workspace / "created.bin"
        gone.write_bytes(b"before")
        checkpoint_id = self.checkpoints.create_checkpoint(self.workspace, [gone.name, created.name])
        gone.unlink()
        created.write_bytes(b"agent-created")
        post_hashes = {created.name: _sha(b"agent-created")}
        with self.assertRaises(UserEditProtectedError):
            self.checkpoints.rollback_to_checkpoint(checkpoint_id, self.workspace, post_hashes)
        self.assertFalse(gone.exists())
        self.assertEqual(created.read_bytes(), b"agent-created")

        self.checkpoints.rollback_to_checkpoint(checkpoint_id, self.workspace, {**post_hashes, gone.name: None})
        self.assertEqual(gone.read_bytes(), b"before")
        self.assertFalse(created.exists())

    def test_checkpoint_and_pending_row_cannot_be_applied_to_another_root(self) -> None:
        target = self.workspace / "file.bin"
        target.write_bytes(b"baseline")
        mutation_id = self._begin(target.name, b"agent")
        checkpoint_id = self.checkpoints.create_checkpoint(self.workspace, [target.name])
        other = self.scratch / "other"
        other.mkdir()
        other_file = other / target.name
        other_file.write_bytes(b"baseline")
        with self.assertRaises(UnsafeWorkspacePathError):
            self.journal.apply_and_commit(mutation_id, other, b"agent")
        with self.assertRaises(UnsafeWorkspacePathError):
            self.journal.reconcile_interrupted_mutations("workspace", other)
        with self.assertRaises(UnsafeWorkspacePathError):
            self.checkpoints.rollback_to_checkpoint(checkpoint_id, other, {}, force_overwrite_user_edits=True)
        self.assertEqual(self._row(mutation_id)["status"], "pending")
        self.assertEqual(other_file.read_bytes(), b"baseline")
        self.assertEqual(target.read_bytes(), b"baseline")


if __name__ == "__main__":
    unittest.main()
