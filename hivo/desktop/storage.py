"""Local, versioned SQLite state for the desktop application."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Self
from uuid import uuid4

from .protocol import (
    ApprovalPolicy,
    ApprovalRequestRecord,
    ChatMessage,
    EventType,
    JsonObject,
    JsonValue,
    ProjectMemoryEntry,
    RoutingMode,
    RunStatus,
    ServerEventEnvelope,
    WorkspaceRecord,
    canonical_json,
)

CURRENT_SCHEMA_VERSION = 2


class StorageMigrationError(RuntimeError):
    """The file cannot be safely opened with this application's schema."""


_TABLES_V1 = {
    "workspaces": (
        "workspace_id TEXT NOT NULL PRIMARY KEY",
        "name TEXT NOT NULL",
        "path TEXT NOT NULL UNIQUE",
        "created_at TEXT NOT NULL",
        "last_opened_at TEXT",
    ),
    "sessions": (
        "session_id TEXT NOT NULL PRIMARY KEY",
        "workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id)",
        "title TEXT NOT NULL",
        "mode TEXT NOT NULL",
        "approval_policy TEXT NOT NULL",
        "pinned INTEGER NOT NULL DEFAULT 0 CHECK(pinned IN (0, 1))",
        "archived INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0, 1))",
        "status TEXT NOT NULL",
        "active_run_id TEXT",
        "last_step_summary TEXT",
        "created_at TEXT NOT NULL",
        "updated_at TEXT NOT NULL",
        "UNIQUE (workspace_id, session_id)",
    ),
    "messages": (
        "message_id TEXT NOT NULL PRIMARY KEY",
        "workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id)",
        "session_id TEXT NOT NULL",
        "run_id TEXT",
        "role TEXT NOT NULL",
        "content TEXT NOT NULL",
        "client_message_id TEXT",
        "token_usage_json TEXT",
        "created_at TEXT NOT NULL",
        "UNIQUE (session_id, client_message_id)",
        "FOREIGN KEY (workspace_id, session_id) REFERENCES sessions(workspace_id, session_id)",
    ),
    "runs": (
        "run_id TEXT NOT NULL PRIMARY KEY",
        "workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id)",
        "session_id TEXT NOT NULL",
        "client_message_id TEXT",
        "prompt TEXT NOT NULL",
        "mode TEXT NOT NULL",
        "approval_policy TEXT NOT NULL",
        "status TEXT NOT NULL",
        "plan_json TEXT",
        "final_diff_json TEXT",
        "verification_json TEXT",
        "stopping_boundary TEXT",
        "error_detail TEXT",
        "started_at TEXT NOT NULL",
        "finished_at TEXT",
        "UNIQUE (session_id, client_message_id)",
        "UNIQUE (workspace_id, session_id, run_id)",
        "FOREIGN KEY (workspace_id, session_id) REFERENCES sessions(workspace_id, session_id)",
    ),
    "approvals": (
        "approval_id TEXT NOT NULL PRIMARY KEY",
        "workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id)",
        "session_id TEXT NOT NULL",
        "run_id TEXT NOT NULL",
        "target_type TEXT NOT NULL",
        "summary TEXT NOT NULL",
        "target_files_json TEXT NOT NULL",
        "command TEXT",
        "plan_hash TEXT",
        "workspace_state_hash TEXT",
        "status TEXT NOT NULL",
        "decided_by TEXT",
        "created_at TEXT NOT NULL",
        "decided_at TEXT",
        "FOREIGN KEY (workspace_id, session_id) REFERENCES sessions(workspace_id, session_id)",
        "FOREIGN KEY (workspace_id, session_id, run_id) REFERENCES runs(workspace_id, session_id, run_id)",
    ),
    "events": (
        "event_id TEXT NOT NULL PRIMARY KEY",
        "workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id)",
        "session_id TEXT NOT NULL",
        "run_id TEXT",
        "seq INTEGER NOT NULL CHECK(seq > 0)",
        "type TEXT NOT NULL",
        "created_at TEXT NOT NULL",
        "payload_json TEXT NOT NULL",
        "UNIQUE (session_id, seq)",
        "FOREIGN KEY (workspace_id, session_id) REFERENCES sessions(workspace_id, session_id)",
    ),
    "checkpoints": (
        "checkpoint_id TEXT NOT NULL PRIMARY KEY",
        "workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id)",
        "session_id TEXT NOT NULL",
        "run_id TEXT",
        "label TEXT NOT NULL",
        "workspace_state_hash TEXT NOT NULL",
        "manifest_json TEXT NOT NULL",
        "created_at TEXT NOT NULL",
        "FOREIGN KEY (workspace_id, session_id) REFERENCES sessions(workspace_id, session_id)",
    ),
    "mutation_journal": (
        "journal_id TEXT NOT NULL PRIMARY KEY",
        "workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id)",
        "session_id TEXT",
        "run_id TEXT",
        "step_id TEXT",
        "rel_path TEXT NOT NULL",
        "operation TEXT NOT NULL",
        "pre_exists INTEGER NOT NULL CHECK(pre_exists IN (0, 1))",
        "pre_sha256 TEXT",
        "backup_blob BLOB",
        "expected_post_sha256 TEXT",
        "status TEXT NOT NULL",
        "conflict_detail TEXT",
        "created_at TEXT NOT NULL",
        "updated_at TEXT NOT NULL",
    ),
    "short_term_context": (
        "session_id TEXT NOT NULL PRIMARY KEY",
        "workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id)",
        "goal TEXT NOT NULL",
        "constraints_json TEXT NOT NULL",
        "decisions_json TEXT NOT NULL",
        "next_step TEXT",
        "summary TEXT NOT NULL",
        "updated_at TEXT NOT NULL",
        "FOREIGN KEY (workspace_id, session_id) REFERENCES sessions(workspace_id, session_id)",
    ),
    "project_memory": (
        "memory_id TEXT NOT NULL PRIMARY KEY",
        "workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id)",
        "kind TEXT NOT NULL",
        "title TEXT NOT NULL",
        "content TEXT NOT NULL",
        "source_type TEXT NOT NULL",
        "source_path TEXT",
        "source_sha256 TEXT",
        "verified INTEGER NOT NULL DEFAULT 0 CHECK(verified IN (0, 1))",
        "stale INTEGER NOT NULL DEFAULT 0 CHECK(stale IN (0, 1))",
        "created_at TEXT NOT NULL",
        "updated_at TEXT NOT NULL",
    ),
    "provider_settings": (
        "profile_id TEXT NOT NULL PRIMARY KEY",
        "orchestrator_provider TEXT NOT NULL",
        "orchestrator_base_url TEXT",
        "orchestrator_model TEXT NOT NULL",
        "orchestrator_api_key_env TEXT",
        "worker_model TEXT NOT NULL",
        "ollama_base_url TEXT NOT NULL",
        "updated_at TEXT NOT NULL",
    ),
}

# Keys are destination versions. v2 indexes existing v1 project memory in place.
MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        *(f"CREATE TABLE {name} ({', '.join(definition)})" for name, definition in _TABLES_V1.items()),
        "CREATE INDEX events_session_seq ON events(session_id, seq)",
    ),
    2: (
        """CREATE VIRTUAL TABLE project_memory_fts USING fts5(
            title, content, content='project_memory', content_rowid='rowid'
        )""",
        """CREATE TRIGGER project_memory_fts_insert AFTER INSERT ON project_memory BEGIN
            INSERT INTO project_memory_fts(rowid, title, content) VALUES (new.rowid, new.title, new.content);
        END""",
        """CREATE TRIGGER project_memory_fts_delete AFTER DELETE ON project_memory BEGIN
            INSERT INTO project_memory_fts(project_memory_fts, rowid, title, content)
                VALUES ('delete', old.rowid, old.title, old.content);
        END""",
        """CREATE TRIGGER project_memory_fts_update AFTER UPDATE ON project_memory BEGIN
            INSERT INTO project_memory_fts(project_memory_fts, rowid, title, content)
                VALUES ('delete', old.rowid, old.title, old.content);
            INSERT INTO project_memory_fts(rowid, title, content) VALUES (new.rowid, new.title, new.content);
        END""",
        "INSERT INTO project_memory_fts(project_memory_fts) VALUES ('rebuild')",
    ),
}


def default_app_data_dir() -> Path:
    """Locate desktop data without consulting the current workspace or creating files."""
    if override := os.environ.get("HIVO_APP_DATA_DIR"):
        location = Path(override).expanduser()
    elif sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        location = (Path(local) if local else Path.home() / "AppData" / "Local") / "MiniHivoDesktop"
    else:
        location = Path.home() / ".local" / "share" / "mini-hivo-desktop"
    if not location.is_absolute():
        raise ValueError("The desktop AppData directory must be absolute")
    return location


@dataclass(frozen=True)
class SessionRecord:
    session_id: str
    workspace_id: str
    title: str
    mode: RoutingMode
    approval_policy: ApprovalPolicy
    pinned: bool
    archived: bool
    status: RunStatus
    active_run_id: str | None
    last_step_summary: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class RunRecord:
    run_id: str
    workspace_id: str
    session_id: str
    client_message_id: str | None
    prompt: str
    mode: RoutingMode
    approval_policy: ApprovalPolicy
    status: RunStatus
    plan: JsonValue
    final_diff: JsonValue
    verification: JsonValue
    stopping_boundary: str | None
    error_detail: str | None
    started_at: str
    finished_at: str | None


@dataclass(frozen=True)
class TurnResult:
    message: ChatMessage
    run: RunRecord
    created: bool


@dataclass(frozen=True)
class CheckpointRecord:
    checkpoint_id: str
    workspace_id: str
    session_id: str
    run_id: str | None
    label: str
    workspace_state_hash: str
    manifest: JsonValue
    created_at: str


@dataclass(frozen=True)
class ProviderSettings:
    profile_id: str
    orchestrator_provider: str
    orchestrator_base_url: str | None
    orchestrator_model: str
    orchestrator_api_key_env: str | None
    worker_model: str
    ollama_base_url: str
    updated_at: str


class _Unchanged(Enum):
    VALUE = 0


_KEEP = _Unchanged.VALUE
_SqlValue = str | int | float | bytes | None
_TERMINAL_RUN_STATUSES = frozenset({
    "completed", "verified", "already_verified", "cancelled", "failed", "failed_provider",
})


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _decode_json(value: str | None) -> JsonValue:
    return json.loads(value) if value is not None else None


def _workspace(row: sqlite3.Row) -> WorkspaceRecord:
    try:
        available = Path(row["path"]).is_dir()
    except OSError:
        available = False
    return WorkspaceRecord(**dict(row), available=available)


def _session(row: sqlite3.Row) -> SessionRecord:
    values = dict(row)
    values.update(pinned=bool(row["pinned"]), archived=bool(row["archived"]))
    return SessionRecord(**values)


def _message(row: sqlite3.Row) -> ChatMessage:
    values = dict(row)
    values["token_usage"] = _decode_json(values.pop("token_usage_json"))
    return ChatMessage.from_dict(values)


def _run(row: sqlite3.Row) -> RunRecord:
    values = dict(row)
    for key in ("plan", "final_diff", "verification"):
        values[key] = _decode_json(values.pop(f"{key}_json"))
    return RunRecord(**values)


def _event(row: sqlite3.Row) -> ServerEventEnvelope:
    values = dict(row)
    values["payload"] = _decode_json(values.pop("payload_json"))
    return ServerEventEnvelope.from_dict(dict(values, ephemeral=False))


def _approval(row: sqlite3.Row) -> ApprovalRequestRecord:
    values = dict(row)
    values["target_files"] = _decode_json(values.pop("target_files_json"))
    return ApprovalRequestRecord.from_dict(values)


def _checkpoint(row: sqlite3.Row) -> CheckpointRecord:
    values = dict(row)
    values["manifest"] = _decode_json(values.pop("manifest_json"))
    return CheckpointRecord(**values)


def _memory(row: sqlite3.Row) -> ProjectMemoryEntry:
    values = dict(row)
    values.update(verified=bool(row["verified"]), stale=bool(row["stale"]))
    return ProjectMemoryEntry.from_dict(values)


class DesktopStorage:
    """A thread-safe SQLite store. An explicit path is for app-owned data or tests."""

    _open_lock = threading.Lock()

    def __init__(self, db_path: Path | None = None) -> None:
        path = db_path if db_path is not None else default_app_data_dir() / "state.sqlite3"
        path = Path(path).expanduser()
        self._db_path = path.parent.resolve() / path.name
        for suffix in ("", "-wal", "-shm", "-journal"):
            member = self.db_path.with_name(self.db_path.name + suffix)
            if member.resolve() != member:
                raise StorageMigrationError("SQLite database and journal files must not be redirected")
        self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._tx_owner: int | None = None
        self._after_commit: list[Callable[[], None]] = []
        self._db: sqlite3.Connection | None = None
        with self._open_lock:
            try:
                db = sqlite3.connect(self._db_path, isolation_level=None, check_same_thread=False)
                self._db = db
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA busy_timeout = 10000")
                db.execute("PRAGMA synchronous = NORMAL")
                db.execute("PRAGMA foreign_keys = ON")
                db.execute("PRAGMA temp_store = MEMORY")
                db.execute("PRAGMA recursive_triggers = ON")
                self._migrate()
                if db.execute("PRAGMA journal_mode = WAL").fetchone()[0] != "wal":
                    raise StorageMigrationError("Unable to enable SQLite WAL mode")
            except BaseException as exc:
                self.close()
                if isinstance(exc, sqlite3.DatabaseError):
                    raise StorageMigrationError(f"Unable to initialize desktop storage: {exc}") from exc
                raise

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connection(self) -> sqlite3.Connection:
        if self._db is None:
            raise RuntimeError("Desktop storage is closed")
        return self._db

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                if self._db.in_transaction:
                    raise RuntimeError("Cannot close desktop storage during a write transaction")
                self._db.close()
                self._db = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Serialize reads with writers. Do not commit, write through, or retain the connection."""
        with self._lock:
            yield self._connection()

    def in_write_transaction(self) -> bool:
        """Whether the calling thread owns the open outermost write transaction."""
        return self._tx_owner == threading.get_ident()

    def defer_until_commit(self, callback: Callable[[], None]) -> bool:
        """Run ``callback`` after the outermost commit, outside the storage lock.

        Returns False when the calling thread has no open write transaction (nothing was scheduled).
        Callbacks are discarded if the transaction or the savepoint that registered them rolls back.
        """
        if not self.in_write_transaction():
            return False
        self._after_commit.append(callback)
        return True

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        """Serialize writes; nested calls use savepoints. Do not commit or retain the connection."""
        callbacks: list[Callable[[], None]] = []
        with self._lock:
            db = self._connection()
            if db.in_transaction:
                mark = len(self._after_commit)
                db.execute("SAVEPOINT desktop_write")
                try:
                    yield db
                    db.execute("RELEASE desktop_write")
                except BaseException:
                    del self._after_commit[mark:]
                    db.execute("ROLLBACK TO desktop_write")
                    db.execute("RELEASE desktop_write")
                    raise
            else:
                db.execute("BEGIN IMMEDIATE")
                self._tx_owner = threading.get_ident()
                self._after_commit = []
                try:
                    yield db
                    db.commit()
                    callbacks = self._after_commit
                except BaseException:
                    db.rollback()
                    raise
                finally:
                    self._tx_owner = None
                    self._after_commit = []
        failure: Exception | None = None
        for callback in callbacks:
            try:
                callback()
            except Exception as exc:
                failure = failure or exc
        if failure is not None:
            raise failure

    def _fetchone(self, sql: str, args: tuple[_SqlValue, ...]) -> sqlite3.Row | None:
        with self._lock:
            return self._connection().execute(sql, args).fetchone()

    def _fetchall(self, sql: str, args: tuple[_SqlValue, ...]) -> list[sqlite3.Row]:
        with self._lock:
            return self._connection().execute(sql, args).fetchall()

    def _require_app_owned_path(self, workspace_path: Path) -> None:
        if self.db_path.is_relative_to(workspace_path):
            raise ValueError("Desktop storage cannot be inside a workspace")

    @staticmethod
    def _validate_schema(db: sqlite3.Connection, version: int) -> None:
        objects = dict(db.execute("SELECT name, type FROM sqlite_schema").fetchall())
        required = {name: "table" for name in _TABLES_V1}
        required["events_session_seq"] = "index"
        if version >= 2:
            required.update(project_memory_fts="table", project_memory_fts_insert="trigger",
                            project_memory_fts_update="trigger", project_memory_fts_delete="trigger")
        for name, kind in required.items():
            if objects.get(name) != kind:
                raise StorageMigrationError(f"Schema v{version} is missing {kind} {name}")
        for name, definitions in _TABLES_V1.items():
            expected = {item.split()[0] for item in definitions} - {"UNIQUE", "FOREIGN"}
            actual = {row["name"] for row in db.execute(f"PRAGMA table_info({name})")}
            if expected != actual:
                raise StorageMigrationError(f"Schema v{version} has invalid columns in {name}")
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise StorageMigrationError(f"Schema v{version} contains foreign key violations")

    def _migrate(self) -> None:
        with self.write_transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if not 0 <= version <= CURRENT_SCHEMA_VERSION:
                raise StorageMigrationError(
                    f"Unsupported database schema version {version}; this app supports up to {CURRENT_SCHEMA_VERSION}"
                )
            integrity = db.execute("PRAGMA quick_check(1)").fetchone()[0]
            if integrity != "ok":
                raise StorageMigrationError(f"SQLite integrity check failed: {integrity}")
            if version == 0:
                if db.execute("SELECT 1 FROM sqlite_schema WHERE substr(name, 1, 7) <> 'sqlite_'").fetchone():
                    raise StorageMigrationError("Refusing to overwrite an unversioned database with existing objects")
            else:
                self._validate_schema(db, version)
                for row in db.execute("SELECT path FROM workspaces"):
                    try:
                        self._require_app_owned_path(Path(row["path"]).resolve())
                    except ValueError as exc:
                        raise StorageMigrationError(str(exc)) from exc
            for target in range(version + 1, CURRENT_SCHEMA_VERSION + 1):
                for statement in MIGRATIONS[target]:
                    db.execute(statement)
                db.execute(f"PRAGMA user_version = {target}")
            if version < CURRENT_SCHEMA_VERSION:
                self._validate_schema(db, CURRENT_SCHEMA_VERSION)

    def upsert_workspace(
        self, workspace_id: str, name: str, path: str | Path, *,
        created_at: str | None = None, last_opened_at: str | None = None,
    ) -> WorkspaceRecord:
        location = Path(path).expanduser().resolve()
        self._require_app_owned_path(location)
        with self.write_transaction() as db:
            row = db.execute(
                """INSERT INTO workspaces (workspace_id, name, path, created_at, last_opened_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(workspace_id) DO UPDATE SET name = excluded.name, path = excluded.path,
                   last_opened_at = COALESCE(excluded.last_opened_at, workspaces.last_opened_at)
                   RETURNING *""",
                (workspace_id, name, str(location), created_at or _timestamp(), last_opened_at),
            ).fetchone()
            return _workspace(row)

    def get_workspace(self, workspace_id: str) -> WorkspaceRecord | None:
        row = self._fetchone("SELECT * FROM workspaces WHERE workspace_id = ?", (workspace_id,))
        return _workspace(row) if row is not None else None

    def get_workspace_by_path(self, path: str | Path) -> WorkspaceRecord | None:
        row = self._fetchone("SELECT * FROM workspaces WHERE path = ?", (str(Path(path).expanduser().resolve()),))
        return _workspace(row) if row is not None else None

    def list_workspaces(self) -> list[WorkspaceRecord]:
        return [_workspace(row) for row in self._fetchall(
            "SELECT * FROM workspaces ORDER BY last_opened_at DESC, created_at DESC, workspace_id", (),
        )]

    def upsert_session(
        self, session_id: str, workspace_id: str, title: str, *,
        mode: RoutingMode = "auto", approval_policy: ApprovalPolicy = "auto_safe",
        pinned: bool = False, archived: bool = False, status: RunStatus = "idle",
        active_run_id: str | None = None, last_step_summary: str | None = None,
        created_at: str | None = None, updated_at: str | None = None,
    ) -> SessionRecord:
        """Replace mutable session fields without changing its workspace or creation time."""
        now = _timestamp()
        with self.write_transaction() as db:
            row = db.execute(
                """INSERT INTO sessions (session_id, workspace_id, title, mode, approval_policy, pinned, archived,
                                         status, active_run_id, last_step_summary, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(session_id) DO UPDATE SET title = excluded.title, mode = excluded.mode,
                   approval_policy = excluded.approval_policy, pinned = excluded.pinned,
                   archived = excluded.archived, status = excluded.status, active_run_id = excluded.active_run_id,
                   last_step_summary = excluded.last_step_summary, updated_at = excluded.updated_at
                   WHERE sessions.workspace_id = excluded.workspace_id RETURNING *""",
                (session_id, workspace_id, title, mode, approval_policy, pinned, archived, status,
                 active_run_id, last_step_summary, created_at or now, updated_at or now),
            ).fetchone()
            if row is None:
                raise sqlite3.IntegrityError("Cannot move a session to a different workspace")
            return _session(row)

    def get_session(self, session_id: str) -> SessionRecord | None:
        row = self._fetchone("SELECT * FROM sessions WHERE session_id = ?", (session_id,))
        return _session(row) if row is not None else None

    def list_sessions(self, workspace_id: str) -> list[SessionRecord]:
        return [_session(row) for row in self._fetchall(
            "SELECT * FROM sessions WHERE workspace_id = ? ORDER BY pinned DESC, updated_at DESC, session_id",
            (workspace_id,),
        )]


    @staticmethod
    def _insert_message(db: sqlite3.Connection, message: ChatMessage) -> None:
        db.execute(
            """INSERT INTO messages (message_id, workspace_id, session_id, run_id, role, content,
                                     client_message_id, token_usage_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (message.message_id, message.workspace_id, message.session_id, message.run_id,
             message.role, message.content, message.client_message_id,
             canonical_json(message.token_usage) if message.token_usage is not None else None, message.created_at),
        )

    def append_user_message_and_create_run(
        self, workspace_id: str, session_id: str, client_message_id: str, prompt: str,
        mode: RoutingMode = "auto", approval_policy: ApprovalPolicy = "auto_safe", *,
        run_id: str | None = None, message_id: str | None = None, created_at: str | None = None,
    ) -> TurnResult:
        """Insert a turn atomically, or return the original message and run on retry."""
        if not client_message_id.strip():
            raise ValueError("client_message_id must not be blank")
        with self.write_transaction() as db:
            key = (workspace_id, session_id, client_message_id)
            row = db.execute(
                "SELECT * FROM runs WHERE workspace_id = ? AND session_id = ? AND client_message_id = ?", key,
            ).fetchone()
            if row is not None:
                message = db.execute(
                    "SELECT * FROM messages WHERE workspace_id = ? AND session_id = ? AND client_message_id = ?", key,
                ).fetchone()
                if message is None or message["run_id"] != row["run_id"] or message["role"] != "user":
                    raise sqlite3.IntegrityError("Stored run does not have a matching user message")
                return TurnResult(_message(message), _run(row), created=False)

            timestamp = created_at or _timestamp()
            run_id = run_id or uuid4().hex
            user = ChatMessage(message_id or uuid4().hex, workspace_id, session_id, run_id,
                               "user", prompt, client_message_id, None, timestamp)
            run = db.execute(
                """INSERT INTO runs (run_id, workspace_id, session_id, client_message_id, prompt, mode,
                                     approval_policy, status, started_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?) RETURNING *""",
                (run_id, workspace_id, session_id, client_message_id, prompt, mode, approval_policy, timestamp),
            ).fetchone()
            self._insert_message(db, user)
            db.execute(
                """UPDATE sessions SET active_run_id = ?, status = 'running', mode = ?, approval_policy = ?,
                   updated_at = ? WHERE session_id = ?""",
                (run_id, mode, approval_policy, timestamp, session_id),
            )
            return TurnResult(user, _run(run), created=True)

    def append_assistant_message(
        self, workspace_id: str, session_id: str, content: str, *, run_id: str | None = None,
        token_usage: JsonObject | None = None, message_id: str | None = None, created_at: str | None = None,
    ) -> ChatMessage:
        message = ChatMessage(message_id or uuid4().hex, workspace_id, session_id, run_id, "assistant",
                              content, None, token_usage, created_at or _timestamp())
        with self.write_transaction() as db:
            self._insert_message(db, message)
            db.execute("UPDATE sessions SET updated_at = ? WHERE session_id = ?", (message.created_at, session_id))
        return message

    def list_messages(self, session_id: str) -> list[ChatMessage]:
        return [_message(row) for row in self._fetchall(
            "SELECT * FROM messages WHERE session_id = ? ORDER BY rowid", (session_id,),
        )]

    def append_event(
        self, workspace_id: str, session_id: str, run_id: str | None,
        event_type: EventType, payload: JsonObject, *, event_id: str | None = None, created_at: str | None = None,
    ) -> ServerEventEnvelope:
        """Persist a durable event and allocate its sequence in the same write transaction."""
        if event_type == "message.delta":
            raise ValueError("message.delta must not be persisted")
        with self.write_transaction() as db:
            seq = db.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE session_id = ?", (session_id,),
            ).fetchone()[0]
            event = ServerEventEnvelope(event_id or uuid4().hex, workspace_id, session_id, run_id, seq,
                                        event_type, False, created_at or _timestamp(), payload)
            db.execute(
                """INSERT INTO events (event_id, workspace_id, session_id, run_id, seq, type, created_at, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (event.event_id, workspace_id, session_id, run_id, event.seq, event.type,
                 event.created_at, canonical_json(event.payload)),
            )
            return event

    def list_events_after(self, session_id: str, after_seq: int) -> list[ServerEventEnvelope]:
        return [_event(row) for row in self._fetchall(
            "SELECT * FROM events WHERE session_id = ? AND seq > ? ORDER BY seq", (session_id, after_seq),
        )]

    def get_run(self, run_id: str) -> RunRecord | None:
        row = self._fetchone("SELECT * FROM runs WHERE run_id = ?", (run_id,))
        return _run(row) if row is not None else None

    def list_runs(self, session_id: str) -> list[RunRecord]:
        return [_run(row) for row in self._fetchall(
            "SELECT * FROM runs WHERE session_id = ? ORDER BY rowid", (session_id,),
        )]

    def save_run_state(
        self, run_id: str, *, status: RunStatus | _Unchanged = _KEEP,
        plan: JsonValue | _Unchanged = _KEEP, final_diff: JsonValue | _Unchanged = _KEEP,
        verification: JsonValue | _Unchanged = _KEEP, stopping_boundary: str | None | _Unchanged = _KEEP,
        error_detail: str | None | _Unchanged = _KEEP, finished_at: str | None | _Unchanged = _KEEP,
    ) -> RunRecord:
        """Update supplied fields only; explicit None clears a nullable field."""
        fields = {"status": status, "plan_json": plan, "final_diff_json": final_diff,
                  "verification_json": verification, "stopping_boundary": stopping_boundary,
                  "error_detail": error_detail, "finished_at": finished_at}
        changes = {
            key: canonical_json(value) if key.endswith("_json") and value is not None else value
            for key, value in fields.items() if value is not _KEEP
        }
        if not changes:
            record = self.get_run(run_id)
            if record is None:
                raise KeyError(run_id)
            return record

        assignments = ", ".join(f"{key} = ?" for key in changes)
        with self.write_transaction() as db:
            row = db.execute(f"UPDATE runs SET {assignments} WHERE run_id = ? RETURNING *",
                             (*changes.values(), run_id)).fetchone()
            if row is None:
                raise KeyError(run_id)
            if status is not _KEEP:
                db.execute(
                    """UPDATE sessions SET status = ?, updated_at = ?, active_run_id = ?
                       WHERE session_id = ? AND active_run_id = ?""",
                    (status, _timestamp(), None if status in _TERMINAL_RUN_STATUSES else run_id,
                     row["session_id"], run_id),
                )
            return _run(row)

    def save_approval(self, approval: ApprovalRequestRecord) -> ApprovalRequestRecord:
        """Insert a request; approval targets cannot be replaced under an existing ID."""
        with self.write_transaction() as db:
            db.execute(
                """INSERT INTO approvals (approval_id, workspace_id, session_id, run_id, target_type, summary,
                                           target_files_json, command, plan_hash, workspace_state_hash, status,
                                           decided_by, created_at, decided_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (approval.approval_id, approval.workspace_id, approval.session_id, approval.run_id,
                 approval.target_type, approval.summary, canonical_json(approval.target_files), approval.command,
                 approval.plan_hash, approval.workspace_state_hash, approval.status, approval.decided_by,
                 approval.created_at, approval.decided_at),
            )
        return approval

    def get_approval(self, approval_id: str) -> ApprovalRequestRecord | None:
        row = self._fetchone("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,))
        return _approval(row) if row is not None else None

    def list_approvals(self, session_id: str, *, run_id: str | None = None) -> list[ApprovalRequestRecord]:
        return [_approval(row) for row in self._fetchall(
            "SELECT * FROM approvals WHERE session_id = ? AND (? IS NULL OR run_id = ?) ORDER BY rowid",
            (session_id, run_id, run_id),
        )]

    def resolve_approval(
        self, approval_id: str, status: str, decided_by: str, *, decided_at: str | None = None,
    ) -> ApprovalRequestRecord | None:
        """Resolve a pending request once; missing or already-resolved requests return None."""
        if not status.strip() or status.strip() == "pending" or not decided_by.strip():
            raise ValueError("A resolved status and decision maker are required")
        with self.write_transaction() as db:
            row = db.execute(
                """UPDATE approvals SET status = ?, decided_by = ?, decided_at = ?
                   WHERE approval_id = ? AND status = 'pending' AND decided_at IS NULL RETURNING *""",
                (status, decided_by, decided_at or _timestamp(), approval_id),
            ).fetchone()
            return _approval(row) if row is not None else None

    def save_checkpoint(self, checkpoint: CheckpointRecord) -> CheckpointRecord:
        with self.write_transaction() as db:
            db.execute(
                """INSERT INTO checkpoints (checkpoint_id, workspace_id, session_id, run_id, label,
                                             workspace_state_hash, manifest_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (checkpoint.checkpoint_id, checkpoint.workspace_id, checkpoint.session_id, checkpoint.run_id,
                 checkpoint.label, checkpoint.workspace_state_hash, canonical_json(checkpoint.manifest),
                 checkpoint.created_at),
            )
        return checkpoint

    def get_checkpoint(self, checkpoint_id: str) -> CheckpointRecord | None:
        row = self._fetchone("SELECT * FROM checkpoints WHERE checkpoint_id = ?", (checkpoint_id,))
        return _checkpoint(row) if row is not None else None

    def list_checkpoints(self, session_id: str) -> list[CheckpointRecord]:
        return [_checkpoint(row) for row in self._fetchall(
            "SELECT * FROM checkpoints WHERE session_id = ? ORDER BY rowid", (session_id,),
        )]

    def upsert_project_memory(self, entry: ProjectMemoryEntry) -> ProjectMemoryEntry:
        with self.write_transaction() as db:
            row = db.execute(
                """INSERT INTO project_memory (memory_id, workspace_id, kind, title, content, source_type,
                                                source_path, source_sha256, verified, stale, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(memory_id) DO UPDATE SET kind = excluded.kind, title = excluded.title,
                   content = excluded.content, source_type = excluded.source_type, source_path = excluded.source_path,
                   source_sha256 = excluded.source_sha256, verified = excluded.verified, stale = excluded.stale,
                   updated_at = excluded.updated_at
                   WHERE project_memory.workspace_id = excluded.workspace_id RETURNING *""",
                (entry.memory_id, entry.workspace_id, entry.kind, entry.title, entry.content, entry.source_type,
                 entry.source_path, entry.source_sha256, entry.verified, entry.stale, entry.created_at,
                 entry.updated_at),
            ).fetchone()
            if row is None:
                raise sqlite3.IntegrityError("Cannot move project memory to a different workspace")
            return _memory(row)

    def search_project_memory(self, workspace_id: str, query: str) -> list[ProjectMemoryEntry]:
        """Search one workspace with a parameterized FTS5 MATCH expression."""
        if not query.strip():
            return []
        return [_memory(row) for row in self._fetchall(
            """SELECT m.* FROM project_memory_fts JOIN project_memory AS m ON m.rowid = project_memory_fts.rowid
               WHERE project_memory_fts MATCH ? AND m.workspace_id = ? ORDER BY rank, m.memory_id""",
            (query, workspace_id),
        )]

    def delete_project_memory(self, workspace_id: str, memory_id: str) -> bool:
        with self.write_transaction() as db:
            return db.execute("DELETE FROM project_memory WHERE workspace_id = ? AND memory_id = ?",
                              (workspace_id, memory_id)).rowcount == 1

    def save_provider_settings(self, settings: ProviderSettings) -> ProviderSettings:
        key_env = settings.orchestrator_api_key_env
        if key_env is not None and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env):
            raise ValueError("orchestrator_api_key_env must be an environment variable name, not a key")
        with self.write_transaction() as db:
            db.execute(
                """INSERT INTO provider_settings (profile_id, orchestrator_provider, orchestrator_base_url,
                                                   orchestrator_model, orchestrator_api_key_env, worker_model,
                                                   ollama_base_url, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(profile_id) DO UPDATE SET orchestrator_provider = excluded.orchestrator_provider,
                   orchestrator_base_url = excluded.orchestrator_base_url,
                   orchestrator_model = excluded.orchestrator_model,
                   orchestrator_api_key_env = excluded.orchestrator_api_key_env, worker_model = excluded.worker_model,
                   ollama_base_url = excluded.ollama_base_url, updated_at = excluded.updated_at""",
                (settings.profile_id, settings.orchestrator_provider, settings.orchestrator_base_url,
                 settings.orchestrator_model, key_env, settings.worker_model, settings.ollama_base_url,
                 settings.updated_at),
            )
        return settings

    def get_provider_settings(self, profile_id: str = "default") -> ProviderSettings | None:
        row = self._fetchone("SELECT * FROM provider_settings WHERE profile_id = ?", (profile_id,))
        return ProviderSettings(**dict(row)) if row is not None else None
