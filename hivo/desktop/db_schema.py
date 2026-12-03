"""SQLite initialization and row conversion for desktop runtime state."""

from __future__ import annotations

from pathlib import Path
import sqlite3

from .protocol import ProjectMemoryEntry, WorkspaceRecord
from .runtime_common import _TERMINAL


_SCHEMA = """
CREATE TABLE IF NOT EXISTS studio_workspaces (
  workspace_id TEXT PRIMARY KEY, path TEXT NOT NULL, path_key TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
  created_at TEXT NOT NULL, last_opened_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS studio_sessions (
  session_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES studio_workspaces,
  title TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, seq INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS studio_runs (
  run_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES studio_sessions,
  client_message_id TEXT NOT NULL, request TEXT NOT NULL, state TEXT NOT NULL, UNIQUE(session_id, client_message_id)
);
CREATE TABLE IF NOT EXISTS studio_messages (
  message_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES studio_sessions, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS studio_events (
  session_id TEXT NOT NULL REFERENCES studio_sessions, seq INTEGER NOT NULL, body TEXT NOT NULL,
  PRIMARY KEY(session_id, seq)
);
CREATE TABLE IF NOT EXISTS studio_settings (name TEXT PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS studio_checkpoints (
  checkpoint_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES studio_sessions,
  run_id TEXT NOT NULL REFERENCES studio_runs, label TEXT NOT NULL, created_at TEXT NOT NULL, restored_at TEXT
);
CREATE TABLE IF NOT EXISTS studio_mutations (
  ordinal INTEGER PRIMARY KEY, checkpoint_id TEXT NOT NULL REFERENCES studio_checkpoints,
  path TEXT NOT NULL, before_bytes BLOB, after_sha TEXT, phase TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS studio_sessions_workspace ON studio_sessions(workspace_id, updated_at);
CREATE INDEX IF NOT EXISTS studio_runs_session ON studio_runs(session_id);
CREATE INDEX IF NOT EXISTS studio_messages_session ON studio_messages(session_id);
CREATE INDEX IF NOT EXISTS studio_checkpoints_session ON studio_checkpoints(session_id);
CREATE INDEX IF NOT EXISTS studio_mutations_checkpoint ON studio_mutations(checkpoint_id);
"""


def open_database(path: Path) -> sqlite3.Connection:
    """Open and initialize a WAL connection; the caller owns the returned connection."""
    connection = sqlite3.connect(path, check_same_thread=False, timeout=5.0)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(_SCHEMA)
        connection.execute("""CREATE TABLE IF NOT EXISTS project_memory (
            memory_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, kind TEXT NOT NULL,
            title TEXT NOT NULL, content TEXT NOT NULL, source_type TEXT NOT NULL,
            source_path TEXT, source_sha256 TEXT, verified INTEGER NOT NULL DEFAULT 0,
            stale INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )""")
    except BaseException:
        connection.close()
        raise
    return connection


def workspace_row_to_record(row: sqlite3.Row, *, available: bool) -> dict:
    """Convert a workspace row using the availability already checked by the service."""
    return WorkspaceRecord(
        row["workspace_id"], row["name"], row["path"], row["created_at"], row["last_opened_at"], available,
    ).to_dict()


def session_row_to_summary(row: sqlite3.Row, state: dict | None = None) -> dict:
    """Build a session summary from its row and latest run state."""
    result = dict(row)
    result.pop("seq", None)
    run = state["run"] if state else None
    result.update(
        status=run["status"] if run else "idle",
        active_run_id=run["run_id"] if run and run["status"] not in _TERMINAL else None,
    )
    return result


def checkpoint_row_to_record(row: sqlite3.Row, files: list[str]) -> dict:
    """Build a checkpoint record using the service's ordered mutation paths."""
    return {**dict(row), "files": files, "target_files": files, "restored": bool(row["restored_at"])}


def memory_row_to_entry(row: sqlite3.Row) -> dict:
    """Convert a fallback project-memory row to its wire entry."""
    return ProjectMemoryEntry(**{**dict(row), "verified": bool(row["verified"]), "stale": bool(row["stale"])}).to_dict()
