"""Durable v2 session records. Nothing read here can start an execution."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from typing import BinaryIO
from uuid import uuid4

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from hivo.app_core.sessions import derive_session_title, is_auto_title_eligible

from .config import DEFAULT_MODEL, state_path
from .safety import redact_secrets
from .trace_sink import trace_path

DATABASE_NAME = "sessions.sqlite3"
_TERMINAL_STATUSES = {"completed", "failed", "cancelled", "blocked"}
_INTERRUPTED_SUMMARY = "Interrupted before completion — not replayed"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    workspace_path TEXT NOT NULL,
    mode TEXT NOT NULL,
    model TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS turns (
    turn_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    prompt TEXT NOT NULL,
    mode TEXT NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running', 'interrupted', 'completed', 'failed', 'cancelled', 'blocked')),
    summary TEXT NOT NULL DEFAULT '',
    response_text TEXT NOT NULL DEFAULT '',
    changed_files_json TEXT NOT NULL DEFAULT '[]',
    unified_diff TEXT NOT NULL DEFAULT '',
    trace_log_path TEXT,
    elapsed_ms REAL,
    created_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS turns_by_session ON turns(session_id, created_at);
"""


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _session_name(name: str) -> str:
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ValueError("Session name must not contain control characters.")
    if not name.strip():
        raise ValueError("Session name must not be empty.")
    return redact_secrets(name.strip())


@dataclass(frozen=True)
class SessionRecord:
    session_id: str
    name: str
    workspace_path: str
    mode: str
    model: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class TurnRecord:
    turn_id: str
    session_id: str
    prompt: str
    mode: str
    model: str
    status: str
    summary: str
    response_text: str
    changed_files_json: str
    unified_diff: str
    trace_log_path: str | None
    elapsed_ms: float | None
    created_at: str
    finished_at: str | None

    @property
    def changed_files(self) -> list[str]:
        return json.loads(self.changed_files_json)


class SqliteSessionStore:
    def __init__(self, state_dir: Path, *, reconcile_running: bool = True) -> None:
        self.state_dir = Path(state_dir).absolute()
        self.path = state_path(self.state_dir, DATABASE_NAME)
        self._turn_locks: dict[str, BinaryIO] = {}
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = state_path(self.state_dir, DATABASE_NAME + suffix)
            if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
                raise ValueError("TUI database files must be private, regular files in the state directory.")
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._locks_dir = state_path(self.state_dir, "locks")
        self._locks_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, timeout=5.0)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA busy_timeout = 5000")
            if self._db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise sqlite3.OperationalError("TUI session database does not support WAL.")
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.executescript(_SCHEMA)
            if reconcile_running:
                self._reconcile_orphaned_turns()
        except BaseException:
            self.close()
            raise

    def _acquire_turn_lock(self, turn_id: str) -> None:
        lock_file = (self._locks_dir / f"{turn_id}.lock").open("a+b")
        try:
            lock_file.seek(0)
            if lock_file.tell() == 0:
                lock_file.write(b"1")
                lock_file.flush()
            lock_file.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            lock_file.close()
            raise
        self._turn_locks[turn_id] = lock_file

    def _release_turn_lock(self, turn_id: str) -> None:
        lock_file = self._turn_locks.pop(turn_id, None)
        if lock_file is None:
            return
        try:
            lock_file.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            lock_file.close()
        try:
            (self._locks_dir / f"{turn_id}.lock").unlink(missing_ok=True)
        except OSError:
            pass

    def _is_turn_locked_live(self, turn_id: str) -> bool:
        if turn_id in self._turn_locks:
            return True
        lock_path = self._locks_dir / f"{turn_id}.lock"
        if not lock_path.is_file():
            return False
        try:
            probe = lock_path.open("r+b")
        except OSError:
            return True
        try:
            probe.seek(0)
            if os.name == "nt":
                msvcrt.locking(probe.fileno(), msvcrt.LK_NBLCK, 1)
                msvcrt.locking(probe.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
            return False
        except OSError:
            return True
        finally:
            probe.close()

    def _reconcile_orphaned_turns(self) -> None:
        running = [
            row[0] for row in self._db.execute("SELECT turn_id FROM turns WHERE status = 'running'").fetchall()
        ]
        orphaned = [turn_id for turn_id in running if not self._is_turn_locked_live(turn_id)]
        if not orphaned:
            return
        now = _timestamp()
        with self._db:
            self._db.executemany(
                "UPDATE turns SET status = 'interrupted', summary = ?, finished_at = ? WHERE turn_id = ? AND status = 'running'",
                [(_INTERRUPTED_SUMMARY, now, turn_id) for turn_id in orphaned],
            )
        for turn_id in orphaned:
            try:
                (self._locks_dir / f"{turn_id}.lock").unlink(missing_ok=True)
            except OSError:
                pass

    def __enter__(self) -> SqliteSessionStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        for turn_id in tuple(self._turn_locks):
            self._release_turn_lock(turn_id)
        self._db.close()

    def create_session(
        self, workspace_path: str | Path, *, name: str | None = None, mode: str = "chat", model: str = DEFAULT_MODEL,
    ) -> SessionRecord:
        session_id = uuid4().hex
        now = _timestamp()
        session = SessionRecord(
            session_id, _session_name(name) if name is not None else f"Session {session_id[:8]}",
            str(Path(workspace_path).resolve()), mode, redact_secrets(model), now, now,
        )
        with self._db:
            self._db.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?)",
                (session.session_id, session.name, session.workspace_path, session.mode,
                 session.model, session.created_at, session.updated_at),
            )
        return session

    def list_sessions(self) -> list[SessionRecord]:
        rows = self._db.execute("SELECT * FROM sessions ORDER BY updated_at DESC, rowid DESC")
        return [SessionRecord(**row) for row in rows]

    def get_session(self, session_id: str) -> SessionRecord:
        row = self._db.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if row is None:
            raise ValueError("No such session. Use /sessions to list sessions.")
        return SessionRecord(**row)

    def resolve_session(self, ref: str) -> SessionRecord:
        ref = ref.strip()
        records = self.list_sessions()
        for record in records:
            if record.session_id == ref:
                return record
        name = redact_secrets(ref).casefold()
        matches = [
            record for record in records if record.name.casefold() == name
            or (len(ref) >= 4 and record.session_id.startswith(ref))
        ]
        if len(matches) > 1:
            raise ValueError("Ambiguous session reference. Use a longer ID from /sessions.")
        if not matches:
            raise ValueError("No such session. Use an ID prefix of at least four characters or an exact name.")
        return matches[0]

    def rename_session(self, session_id: str, name: str) -> SessionRecord:
        with self._db:
            self._db.execute(
                "UPDATE sessions SET name = ?, updated_at = ? WHERE session_id = ?",
                (_session_name(name), _timestamp(), session_id),
            )
        return self.get_session(session_id)

    def configure_session(self, session_id: str, *, mode: str, model: str) -> SessionRecord:
        with self._db:
            self._db.execute(
                "UPDATE sessions SET mode = ?, model = ?, updated_at = ? WHERE session_id = ?",
                (mode, redact_secrets(model), _timestamp(), session_id),
            )
        return self.get_session(session_id)

    def _first_turn_title(self, session: SessionRecord, prompt: str) -> str | None:
        """Name a still-unnamed session after its first prompt; never replace a chosen title."""
        if not is_auto_title_eligible(session.name):
            return None
        if self._db.execute("SELECT 1 FROM turns WHERE session_id = ? LIMIT 1", (session.session_id,)).fetchone():
            return None
        title = derive_session_title(prompt)
        return None if is_auto_title_eligible(title) else _session_name(title)

    def start_turn(
        self, session_id: str, prompt: str, *, mode: str | None = None, model: str | None = None,
    ) -> TurnRecord:
        turn_id = uuid4().hex
        log = trace_path(self.state_dir, session_id, turn_id)
        now = _timestamp()
        with self._db:
            session = self.get_session(session_id)
            title = self._first_turn_title(session, prompt)
            self._db.execute(
                """INSERT INTO turns (turn_id, session_id, prompt, mode, model, status, trace_log_path, created_at)
                   VALUES (?, ?, ?, ?, ?, 'running', ?, ?)""",
                (turn_id, session_id, redact_secrets(prompt), mode or session.mode,
                 redact_secrets(model or session.model), str(log), now),
            )
            if title is not None:
                self._db.execute(
                    "UPDATE sessions SET updated_at = ?, name = ? WHERE session_id = ? AND name = ?",
                    (now, title, session_id, session.name),
                )
            else:
                self._db.execute(
                    "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
                    (now, session_id),
                )
        self._acquire_turn_lock(turn_id)
        return self.get_turn(turn_id)

    def get_turn(self, turn_id: str) -> TurnRecord:
        row = self._db.execute("SELECT * FROM turns WHERE turn_id = ?", (turn_id,)).fetchone()
        if row is None:
            raise ValueError("No such turn.")
        return TurnRecord(**row)

    def finish_turn(
        self,
        turn_id: str,
        *,
        status: str,
        summary: str,
        response_text: str = "",
        changed_files: Sequence[str] = (),
        unified_diff: str = "",
        elapsed_ms: float = 0.0,
    ) -> TurnRecord:
        if status not in _TERMINAL_STATUSES:
            raise ValueError("Turn must finish with a terminal route status.")
        try:
            now = _timestamp()
            with self._db:
                updated = self._db.execute(
                    """UPDATE turns SET status = ?, summary = ?, response_text = ?, changed_files_json = ?,
                       unified_diff = ?, elapsed_ms = ?, finished_at = ? WHERE turn_id = ? AND status = 'running'""",
                    (status, redact_secrets(summary), redact_secrets(response_text),
                     json.dumps([redact_secrets(path) for path in changed_files]),
                     redact_secrets(unified_diff), elapsed_ms, now, turn_id),
                )
                if updated.rowcount != 1:
                    raise ValueError("Only a running turn can be finished.")
                self._db.execute(
                    "UPDATE sessions SET updated_at = ? WHERE session_id = (SELECT session_id FROM turns WHERE turn_id = ?)",
                    (now, turn_id),
                )
        finally:
            self._release_turn_lock(turn_id)
        return self.get_turn(turn_id)

    def history(self, session_id: str, *, limit: int = 20) -> list[TurnRecord]:
        rows = self._db.execute(
            "SELECT * FROM turns WHERE session_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (session_id, max(0, limit)),
        )
        return [TurnRecord(**row) for row in rows]

    def latest_diff(self, session_id: str) -> str:
        row = self._db.execute(
            """SELECT unified_diff FROM turns WHERE session_id = ? AND unified_diff <> ''
               ORDER BY created_at DESC, rowid DESC LIMIT 1""",
            (session_id,),
        ).fetchone()
        return row[0] if row is not None else ""
