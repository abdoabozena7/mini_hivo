"""AppData-only recovery records for desktop workspace file mutations."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import stat
import tempfile
from typing import Literal, NoReturn
from uuid import uuid4

from .protocol import canonical_json, sha256_hex


PathArg = str | os.PathLike[str]
ReconciledStatus = Literal["aborted_clean", "recovered_unverified_write", "conflict_user_modified"]


class UnsafeWorkspacePathError(ValueError):
    """The path or storage location is not safe for this workspace operation."""


class UserEditProtectedError(PermissionError):
    """The current file is not the known agent postimage or the restore target."""

    def __init__(self, paths: Iterable[str]) -> None:
        self.paths = tuple(paths)
        super().__init__(f"Refusing to overwrite changed workspace files: {', '.join(self.paths)}")


class SimulatedMutationCrash(RuntimeError):
    """The disk change landed, but the mutation was intentionally left pending."""


@dataclass(frozen=True)
class ReconciliationReport:
    mutation_id: str
    workspace_id: str
    rel_path: str
    status: ReconciledStatus
    pre_sha256: str | None
    expected_post_sha256: str | None
    disk_sha256: str | None
    conflict: bool
    preserved_user_edit: bool
    detail: str | None = None


_IS_WINDOWS_RESERVED = getattr(ntpath, "isreserved", lambda name: PureWindowsPath(name).is_reserved())
_UNKNOWN_POSTIMAGE = object()
_ENV_TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist")
_SECRET_FILE_NAMES = frozenset({
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", ".netrc", ".npmrc", ".pypirc", ".git-credentials",
})
_SECRET_FILE_SUFFIXES = (".pem", ".key", ".pfx", ".p12")


def _is_secret_name(part: str) -> bool:
    lowered = part.casefold()
    if lowered == ".env" or lowered.startswith(".env."):
        return not lowered.endswith(_ENV_TEMPLATE_SUFFIXES)
    return lowered in _SECRET_FILE_NAMES or lowered.endswith(_SECRET_FILE_SUFFIXES)


def _workspace_root(path: PathArg) -> Path:
    root = Path(path).resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(root)
    return root


def _relative_path(path: PathArg) -> str:
    raw = os.fspath(path).replace("\\", "/")
    parts = [part for part in raw.split("/") if part not in {"", "."}]
    if raw.startswith("/") or not parts or any(
        part == ".." or ":" in part or "\0" in part or part.endswith((".", " "))
        or _IS_WINDOWS_RESERVED(part) or _is_secret_name(part)
        for part in parts
    ):
        raise UnsafeWorkspacePathError(f"Not a safe workspace-relative file: {path!r}")
    return "/".join(parts)


def _workspace_file(root: Path, rel_path: PathArg) -> Path:
    parts = _relative_path(rel_path).split("/")
    candidate = root
    for index, part in enumerate(parts):
        candidate /= part
        try:
            entry = candidate.lstat()
        except FileNotFoundError:
            candidate = candidate.joinpath(*parts[index + 1:])
            break
        expected_type = stat.S_ISREG if index == len(parts) - 1 else stat.S_ISDIR
        if (
            not expected_type(entry.st_mode)
            or getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise UnsafeWorkspacePathError(f"Expected a regular workspace file without links: {rel_path!r}")
    resolved = candidate.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise UnsafeWorkspacePathError(f"File resolves outside the workspace: {rel_path!r}")
    _relative_path(resolved.relative_to(root))  # Also check Windows long names reached through aliases.
    return resolved


def _storage_location(path: Path, root: Path, *, directory: bool = False) -> Path:
    resolved = path.resolve()
    if path.is_relative_to(root) or resolved.is_relative_to(root) or (directory and root.is_relative_to(resolved)):
        raise UnsafeWorkspacePathError("AppData storage must be outside the workspace")
    return resolved


def _read_file(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _digest(data: bytes | None) -> str | None:
    if data is not None and not isinstance(data, bytes):
        raise TypeError("File content must be bytes or None for deletion")
    return None if data is None else sha256_hex(data)


def _sync_directory(path: Path) -> None:
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _write_file(path: Path, data: bytes | None, *, recheck: Callable[[], None] | None = None) -> None:
    if data is None:
        if recheck is not None:
            recheck()
        try:
            path.unlink()
        except FileNotFoundError:
            return
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, scratch_name = tempfile.mkstemp(prefix=".hivo-write-", dir=path.parent)
        scratch = Path(scratch_name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                if hasattr(os, "fchmod"):
                    try:
                        mode = path.lstat().st_mode
                    except FileNotFoundError:
                        pass
                    else:
                        if stat.S_ISREG(mode):
                            os.fchmod(stream.fileno(), mode & 0o777)
                stream.flush()
                os.fsync(stream.fileno())
            if recheck is not None:
                recheck()
            os.replace(scratch, path)
        finally:
            scratch.unlink(missing_ok=True)
    _sync_directory(path.parent)


def _write_workspace_file(
    root: Path, rel_path: str, data: bytes | None, current_sha: str | None, *, force: bool = False,
) -> None:
    target = _workspace_file(root, rel_path)

    def recheck() -> None:
        if _workspace_file(root, rel_path) != target:
            raise UnsafeWorkspacePathError(f"Workspace path changed: {rel_path!r}")
        if not force and _digest(_read_file(target)) != current_sha:
            raise UserEditProtectedError((rel_path,))

    recheck()
    if force or _digest(data) != current_sha:
        _write_file(target, data, recheck=recheck)


def _simulate_crash() -> NoReturn:
    raise SimulatedMutationCrash("Interrupted after disk write, before journal commit")


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _finish_mutation(
    db: sqlite3.Connection, mutation_id: str, status: str, detail: str | None = None,
) -> None:
    db.execute("""
        UPDATE mutation_journal SET status = ?, conflict_detail = ?, updated_at = ? WHERE journal_id = ?
    """, (status, detail, _timestamp(), mutation_id))
    db.execute("UPDATE mutation_journal_paths SET pending_target = NULL WHERE journal_id = ?", (mutation_id,))


class MutationJournal:
    """Persist a preimage before writing and never replay pending work on reopen.

    Use a dedicated AppData database or a shared database already initialized by DesktopStorage.
    """

    def __init__(self, sqlite_path: PathArg) -> None:
        self.sqlite_path = Path(os.path.abspath(sqlite_path))

    @contextmanager
    def _transaction(self, root: Path) -> Iterator[sqlite3.Connection]:
        path = _storage_location(self.sqlite_path, root)
        for suffix in ("-wal", "-shm", "-journal"):
            _storage_location(path.with_name(path.name + suffix), root)
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            if db.execute("PRAGMA journal_mode = WAL").fetchone()[0] != "wal":
                raise sqlite3.OperationalError("Mutation journal requires WAL mode")
            db.execute("PRAGMA synchronous = FULL")  # Each transaction commit flushes the WAL.
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS mutation_journal (
                        journal_id TEXT NOT NULL PRIMARY KEY,
                        workspace_id TEXT NOT NULL,
                        session_id TEXT,
                        run_id TEXT,
                        step_id TEXT,
                        rel_path TEXT NOT NULL,
                        operation TEXT NOT NULL,
                        pre_exists INTEGER NOT NULL CHECK (pre_exists IN (0, 1)),
                        pre_sha256 TEXT,
                        backup_blob BLOB,
                        expected_post_sha256 TEXT,
                        status TEXT NOT NULL,
                        conflict_detail TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                """)
                db.execute("""
                    CREATE TABLE IF NOT EXISTS mutation_journal_paths (
                        journal_id TEXT NOT NULL PRIMARY KEY REFERENCES mutation_journal(journal_id),
                        workspace_root TEXT NOT NULL,
                        pending_target TEXT UNIQUE
                    )
                """)
                db.execute("""
                    CREATE INDEX IF NOT EXISTS mutation_pending_workspace ON mutation_journal (workspace_id)
                    WHERE status = 'pending'
                """)
                yield db

    def begin_mutation(
        self, workspace_id: str, session_id: str, run_id: str, step_id: str,
        workspace_root: PathArg, rel_path: PathArg, new_bytes: bytes | None,
    ) -> str:
        """Stage a write (or deletion) and return its durable pending mutation ID."""
        root = _workspace_root(workspace_root)
        expected = _digest(new_bytes)
        _workspace_file(root, rel_path)
        mutation_id = uuid4().hex
        with self._transaction(root) as db:
            target = _workspace_file(root, rel_path)
            before = _read_file(target)
            now = _timestamp()
            db.execute("""
                INSERT INTO mutation_journal (
                    journal_id, workspace_id, session_id, run_id, step_id, rel_path, operation,
                    pre_exists, pre_sha256, backup_blob, expected_post_sha256, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            """, (
                mutation_id, workspace_id, session_id, run_id, step_id, target.relative_to(root).as_posix(),
                "delete" if new_bytes is None else "write", int(before is not None), _digest(before),
                before, expected, now, now,
            ))
            cursor = db.execute("""
                INSERT INTO mutation_journal_paths (journal_id, workspace_root, pending_target)
                VALUES (?, ?, ?) ON CONFLICT (pending_target) DO NOTHING
            """, (mutation_id, str(root), os.path.normcase(str(target))))
            if cursor.rowcount == 0:
                raise ValueError(f"A pending mutation already exists for {rel_path!r}")
        return mutation_id

    def apply_and_commit(
        self, mutation_id: str, workspace_root: PathArg, new_bytes: bytes | None, *,
        crash_after_disk_write_before_commit: bool = False,
    ) -> None:
        """Apply exactly the staged payload, verify disk bytes, and then commit."""
        root = _workspace_root(workspace_root)
        expected = _digest(new_bytes)
        with self._transaction(root) as db:
            row = db.execute("""
                SELECT paths.workspace_root, journal.rel_path, journal.pre_sha256,
                       journal.expected_post_sha256, journal.status
                FROM mutation_journal AS journal LEFT JOIN mutation_journal_paths AS paths USING (journal_id)
                WHERE journal.journal_id = ?
            """, (mutation_id,)).fetchone()
            if row is None:
                raise KeyError(mutation_id)
            if row["status"] != "pending" or row["expected_post_sha256"] != expected:
                raise ValueError("Mutation is not pending with the supplied payload")
            if row["workspace_root"] is None or Path(row["workspace_root"]) != root:
                raise UnsafeWorkspacePathError("Mutation is not bound to this workspace root")
            _write_workspace_file(root, row["rel_path"], new_bytes, row["pre_sha256"])
            if _digest(_read_file(_workspace_file(root, row["rel_path"]))) != expected:
                raise OSError(f"Written file did not match the journaled digest: {row['rel_path']!r}")
            if crash_after_disk_write_before_commit:
                _simulate_crash()
            _finish_mutation(db, mutation_id, "committed")

    def reconcile_interrupted_mutations(
        self, workspace_id: str, workspace_root: PathArg,
    ) -> list[ReconciliationReport]:
        """Classify pending rows without modifying, restoring, or replaying workspace files."""
        root = _workspace_root(workspace_root)
        reports: list[ReconciliationReport] = []
        with self._transaction(root) as db:
            rows = db.execute("""
                SELECT journal.journal_id, paths.workspace_root, journal.rel_path, journal.pre_sha256,
                       journal.expected_post_sha256
                FROM mutation_journal AS journal LEFT JOIN mutation_journal_paths AS paths USING (journal_id)
                WHERE journal.workspace_id = ? AND journal.status = 'pending' ORDER BY journal.rowid
            """, (workspace_id,)).fetchall()
            for row in rows:
                if row["workspace_root"] is None or Path(row["workspace_root"]) != root:
                    raise UnsafeWorkspacePathError("Pending mutation is not bound to this workspace root")
                rel_path = row["rel_path"]
                disk_sha, detail = None, None
                status: ReconciledStatus
                try:
                    disk_sha = _digest(_read_file(_workspace_file(root, rel_path)))
                except UnsafeWorkspacePathError as exc:
                    status, detail = "conflict_user_modified", str(exc)
                else:
                    if disk_sha == row["pre_sha256"]:
                        status = "aborted_clean"
                    elif disk_sha == row["expected_post_sha256"]:
                        status = "recovered_unverified_write"
                    else:
                        status = "conflict_user_modified"
                        detail = "Current file matches neither journaled digest; left untouched."
                conflict = status == "conflict_user_modified"
                _finish_mutation(db, row["journal_id"], status, detail)
                reports.append(ReconciliationReport(
                    row["journal_id"], workspace_id, rel_path, status, row["pre_sha256"],
                    row["expected_post_sha256"], disk_sha, conflict, conflict, detail,
                ))
        return reports


class AppDataCheckpointManager:
    """Keep content-addressed file snapshots and their manifests outside workspaces."""

    def __init__(self, checkpoints_dir: PathArg) -> None:
        self.checkpoints_dir = Path(os.path.abspath(checkpoints_dir))

    @staticmethod
    def _artifact(store: Path, directory: str, name: str) -> Path:
        path = (store / directory / name).resolve()
        if not path.is_relative_to(store) or path == store:
            raise UnsafeWorkspacePathError("Checkpoint artifact resolves outside AppData storage")
        return path

    def create_checkpoint(self, workspace_root: PathArg, tracked_paths: Iterable[PathArg]) -> str:
        """Snapshot exactly the supplied paths; an absent file is recorded as such."""
        root = _workspace_root(workspace_root)
        store = _storage_location(self.checkpoints_dir, root, directory=True)
        targets = {_workspace_file(root, rel).relative_to(root).as_posix() for rel in tracked_paths}
        hashes: dict[str, str | None] = {}
        for rel_path in sorted(targets):
            data = _read_file(_workspace_file(root, rel_path))
            digest = _digest(data)
            hashes[rel_path] = digest
            if digest is not None:
                blob = self._artifact(store, "blobs", digest)
                existing = _read_file(blob)
                if existing is None:
                    _write_file(blob, data)
                elif _digest(existing) != digest:
                    raise ValueError(f"Existing checkpoint blob is corrupt: {digest}")
        checkpoint_id = uuid4().hex
        manifest = canonical_json({"workspace_root": str(root), "files": hashes}).encode("utf-8")
        _write_file(self._artifact(store, "manifests", checkpoint_id + ".json"), manifest)
        return checkpoint_id

    def rollback_to_checkpoint(
        self, checkpoint_id: str, workspace_root: PathArg, last_agent_post_hashes: Mapping[str, str | None], *,
        force_overwrite_user_edits: bool = False,
    ) -> list[str]:
        """Preflight every tracked path and restore only known or explicitly authorized changes.

        Use an explicit None hash for a known agent deletion. A missing hash provides no authority.
        Returns the relative paths restored; unrelated files are not considered for deletion.
        Conflicts found in preflight prevent every write. Individual replaces are atomic, not the whole restore.
        """
        if not re.fullmatch(r"[0-9a-f]{32}", checkpoint_id):
            raise ValueError("Invalid checkpoint ID")
        root = _workspace_root(workspace_root)
        store = _storage_location(self.checkpoints_dir, root, directory=True)
        manifest = json.loads(self._artifact(store, "manifests", checkpoint_id + ".json").read_bytes())
        if Path(manifest["workspace_root"]) != root:
            raise UnsafeWorkspacePathError("Checkpoint belongs to another workspace root")
        force = force_overwrite_user_edits is True
        known = {os.path.normcase(_relative_path(path)): digest for path, digest in last_agent_post_hashes.items()}
        conflicts: list[str] = []
        changes: list[tuple[str, str | None, str | None]] = []
        for rel_path, checkpoint_sha in manifest["files"].items():
            target = _workspace_file(root, rel_path)
            current_sha = _digest(_read_file(target))
            if current_sha == checkpoint_sha:
                continue
            if not force and current_sha != known.get(os.path.normcase(rel_path), _UNKNOWN_POSTIMAGE):
                conflicts.append(rel_path)
            changes.append((rel_path, current_sha, checkpoint_sha))
        if conflicts:
            raise UserEditProtectedError(conflicts)

        blobs: dict[str | None, bytes | None] = {None: None}
        for _, _, checkpoint_sha in changes:
            if checkpoint_sha not in blobs:
                if not re.fullmatch(r"[0-9a-f]{64}", checkpoint_sha):
                    raise ValueError("Invalid checkpoint blob digest")
                data = self._artifact(store, "blobs", checkpoint_sha).read_bytes()
                if _digest(data) != checkpoint_sha:
                    raise ValueError(f"Checkpoint blob is corrupt: {checkpoint_sha}")
                blobs[checkpoint_sha] = data
        for rel_path, current_sha, checkpoint_sha in changes:
            _write_workspace_file(root, rel_path, blobs[checkpoint_sha], current_sha, force=force)
        return [rel_path for rel_path, _, _ in changes]
