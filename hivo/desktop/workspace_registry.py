"""AppData workspace metadata and exclusive writer leases for Studio."""

from __future__ import annotations

import errno
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, Protocol, Self
from weakref import WeakValueDictionary

from .protocol import WorkspaceRecord, sha256_hex

if os.name == "nt":
    import msvcrt
else:
    import fcntl


_SCHEMA = """
    CREATE TABLE IF NOT EXISTS workspaces (
        workspace_id TEXT PRIMARY KEY NOT NULL,
        name TEXT NOT NULL,
        path TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL,
        last_opened_at TEXT
    )
"""
_SELECT = "SELECT workspace_id, name, path, created_at, last_opened_at FROM workspaces"
_DB_TIMEOUT = 5.0
_PROCESS_LOCKS = WeakValueDictionary()
_PROCESS_LOCKS_GUARD = threading.Lock()


class WorkspaceBusyError(RuntimeError):
    """Another writer already holds the workspace lease."""


class _Storage(Protocol):
    @property
    def db_path(self) -> Path | str: ...


def _workspace_id(canonical_path: Path) -> str:
    return "ws_" + sha256_hex(os.path.normcase(str(canonical_path)))[:16]


def compute_workspace_id(path: Path | str) -> str:
    """Return the stable ID of a canonical filesystem path."""
    return _workspace_id(Path(path).resolve())


class WorkspaceWriteLease:
    """Acquire a writer lock immediately; release it explicitly or on context exit."""

    def __init__(self, locks_dir: Path, workspace_id: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", workspace_id) or (
            os.name == "nt" and re.fullmatch(r"CON|PRN|AUX|NUL|(?:COM|LPT)[1-9]", workspace_id, re.I)
        ):
            raise ValueError("Invalid workspace ID for a lock file")
        locks_dir = locks_dir.resolve()
        self.lock_path = locks_dir / f"{workspace_id}.lock"
        resolved_lock_path = self.lock_path.resolve()
        if resolved_lock_path != self.lock_path:
            raise ValueError("Workspace lock files must not be redirected")
        self._state_lock = threading.Lock()
        self._entered = False
        key = os.path.normcase(str(resolved_lock_path))
        busy = f"Workspace {workspace_id!r} already has a writer"

        with _PROCESS_LOCKS_GUARD:
            process_lock = _PROCESS_LOCKS.get(key)
            if process_lock is None:
                _PROCESS_LOCKS[key] = process_lock = threading.Lock()
        if not process_lock.acquire(blocking=False):
            raise WorkspaceBusyError(busy)

        try:
            locks_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            handle = self.lock_path.open("a+b")
            try:
                if os.name == "nt":
                    # A Windows byte-range lock starts at the current file position, even past EOF.
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BaseException as exc:
                handle.close()
                if isinstance(exc, OSError) and exc.errno in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}:
                    raise WorkspaceBusyError(busy) from exc
                raise
        except BaseException:
            process_lock.release()
            raise
        self._process_lock = process_lock
        self._handle: BinaryIO | None = handle

    def __enter__(self) -> Self:
        with self._state_lock:
            if self._handle is None or self._entered:
                raise RuntimeError("A workspace lease cannot be entered twice or after release")
            self._entered = True
        return self

    def __exit__(self, *_: object) -> None:
        self.release()

    def release(self) -> None:
        """Unlock and close the handle, leaving the shared lock file in place."""
        with self._state_lock:
            handle = self._handle
            if handle is None:
                return
            self._handle = None
            try:
                with handle:
                    if os.name == "nt":
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                self._process_lock.release()


def _enable_wal(db: sqlite3.Connection) -> None:
    deadline = time.monotonic() + _DB_TIMEOUT
    while True:
        try:
            mode = db.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            break
        except sqlite3.OperationalError as exc:
            # Simultaneous first opens can race to change the database's journal mode.
            if exc.sqlite_errorcode not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)
    if mode != "wal":
        raise sqlite3.OperationalError("The workspace registry requires SQLite WAL mode")


def _record(row: sqlite3.Row) -> WorkspaceRecord:
    try:
        available = Path(row["path"]).is_dir()
    except OSError:
        available = False
    return WorkspaceRecord(**dict(row), available=available)


class WorkspaceRegistry:
    """Manage workspace identities without changing session, run, or approval state.

    Storage objects supply a ``db_path`` and optionally ``locks_dir``. A bare
    AppData database path uses its sibling ``locks`` directory.
    """

    def __init__(self, storage_or_db_path: _Storage | Path | str) -> None:
        if isinstance(storage_or_db_path, (str, os.PathLike)):
            db_path, locks_dir = storage_or_db_path, None
        else:
            db_path = storage_or_db_path.db_path
            locks_dir = getattr(storage_or_db_path, "locks_dir", None)
        self.db_path = Path(db_path).resolve()
        self.locks_dir = Path(locks_dir if locks_dir is not None else self.db_path.parent / "locks").resolve()
        self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self._connect() as db:
            _enable_wal(db)
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.db_path, timeout=_DB_TIMEOUT)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    def register_or_open(self, path: Path | str) -> WorkspaceRecord:
        try:
            canonical = Path(path).resolve()
            is_directory = canonical.is_dir()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"Not an accessible workspace directory: {path!s}") from exc
        if not is_directory:
            raise ValueError(f"Not an existing workspace directory: {path!s}")
        if self.db_path.is_relative_to(canonical) or self.locks_dir.resolve().is_relative_to(canonical):
            raise ValueError("Desktop AppData must be outside the workspace")

        workspace_id = _workspace_id(canonical)
        query = _SELECT + " WHERE workspace_id = ?"
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(query, (workspace_id,)).fetchone()
            now = datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
            if existing is None:
                db.execute(
                    "INSERT INTO workspaces (workspace_id, name, path, created_at, last_opened_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (workspace_id, canonical.name or canonical.anchor, str(canonical), now, now),
                )
            else:
                if os.path.normcase(existing["path"]) != os.path.normcase(str(canonical)):
                    raise ValueError(f"Workspace ID collision: {workspace_id!r}")
                db.execute("UPDATE workspaces SET last_opened_at = ? WHERE workspace_id = ?", (now, workspace_id))
            row = db.execute(query, (workspace_id,)).fetchone()
        return _record(row)

    def list_workspaces(self) -> list[WorkspaceRecord]:
        with self._connect() as db:
            rows = db.execute(_SELECT + " ORDER BY last_opened_at DESC, created_at DESC, workspace_id").fetchall()
        return [_record(row) for row in rows]

    def get_workspace(self, workspace_id: str) -> WorkspaceRecord | None:
        with self._connect() as db:
            row = db.execute(_SELECT + " WHERE workspace_id = ?", (workspace_id,)).fetchone()
        return _record(row) if row is not None else None

    def acquire_writer_lease(self, workspace_id: str) -> WorkspaceWriteLease:
        """Acquire the registered workspace's writer lease, or fail without waiting."""
        workspace = self.get_workspace(workspace_id)
        if workspace is None:
            raise KeyError(workspace_id)
        locks_dir = self.locks_dir.resolve()
        if locks_dir.is_relative_to(Path(workspace.path).resolve()):
            raise ValueError("The AppData locks directory must be outside the workspace")
        return WorkspaceWriteLease(locks_dir, workspace.workspace_id)
