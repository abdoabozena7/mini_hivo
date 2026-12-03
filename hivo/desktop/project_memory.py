"""Project-scoped long-term memory with provenance and on-read freshness checks.

Rows live only in the application database (never inside the user's project folder) and
every query is scoped by ``workspace_id``. Only two admission paths exist: explicit user
decisions and facts promoted from a verification that really executed checks.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from .protocol import ProjectMemoryEntry, redact_sensitive_text, sha256_hex

SOURCE_USER_DECISION = "user_decision"
SOURCE_VERIFIED_FACT = "verified_fact"

# Column-for-column the same table as DesktopStorage's v1 ``project_memory`` (the workspace
# foreign key only exists where a ``workspaces`` table does). The FTS index and its triggers are
# DesktopStorage's schema-v2 statements, applied unchanged by ``_ensure_schema``.
_TABLE = """
CREATE TABLE IF NOT EXISTS project_memory (
    memory_id TEXT NOT NULL PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    source_type TEXT NOT NULL,
    source_path TEXT,
    source_sha256 TEXT,
    verified INTEGER NOT NULL DEFAULT 0 CHECK(verified IN (0, 1)),
    stale INTEGER NOT NULL DEFAULT 0 CHECK(stale IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""
_INDEX = "CREATE INDEX IF NOT EXISTS idx_project_memory_workspace ON project_memory(workspace_id, stale)"
_FTS_OBJECTS = (
    ("project_memory_fts", "table"), ("project_memory_fts_insert", "trigger"),
    ("project_memory_fts_delete", "trigger"), ("project_memory_fts_update", "trigger"),
)

_COLUMNS = (
    "memory_id, workspace_id, kind, title, content, source_type, source_path, "
    "source_sha256, verified, stale, created_at, updated_at"
)
_THINK_TAG = re.compile(r"<think\b[^>]*>|</think\s*>", re.IGNORECASE)
_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
_MAX_QUERY_TOKENS = 32


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def strip_think_blocks(text: str) -> str:
    """Remove ``<think>`` blocks with depth tracking so nested blocks cannot leak their outer tail.

    An unterminated block drops everything after its opening tag; stray closing tags are removed.
    """
    parts: list[str] = []
    depth = 0
    position = 0
    for tag in _THINK_TAG.finditer(text):
        if depth == 0:
            parts.append(text[position:tag.start()])
        position = tag.end()
        token = tag.group(0)
        if token.startswith("</"):
            depth = max(0, depth - 1)
        elif not token.endswith("/>"):
            depth += 1
    if depth == 0:
        parts.append(text[position:])
    return "".join(parts)


def _clean_text(text: object, field: str) -> str:
    if not isinstance(text, str):
        raise TypeError(f"{field} must be a string")
    text = redact_sensitive_text(strip_think_blocks(text)).strip()
    if not text:
        raise ValueError(f"{field} must not be empty")
    return text


def _require_id(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _resolve_in_root(workspace_root: str | Path, source_path: str | Path) -> tuple[Path, str]:
    """Resolve ``source_path`` strictly inside ``workspace_root``; return (absolute, posix-relative)."""
    root = Path(workspace_root).resolve()
    candidate = Path(source_path)
    target = (candidate if candidate.is_absolute() else root / candidate).resolve()
    try:
        relative = target.relative_to(root)
    except ValueError:
        raise ValueError("source_path must be inside workspace_root") from None
    if not relative.parts:
        raise ValueError("source_path must name a file inside workspace_root")
    return target, PurePosixPath(*relative.parts).as_posix()


def _file_sha256(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        return sha256_hex(path.read_bytes())
    except OSError:
        return None


def fts_match_query(text: str) -> str:
    """Build a crash-proof FTS5 query: quoted alphanumeric tokens (Arabic included) joined by OR."""
    seen: list[str] = []
    for token in _TOKEN.findall(text or ""):
        token = token.lower()
        if token not in seen:
            seen.append(token)
        if len(seen) >= _MAX_QUERY_TOKENS:
            break
    return " OR ".join(f'"{token}"' for token in seen)


def _entry(row: tuple) -> ProjectMemoryEntry:
    return ProjectMemoryEntry(
        memory_id=row[0], workspace_id=row[1], kind=row[2], title=row[3], content=row[4],
        source_type=row[5], source_path=row[6], source_sha256=row[7], verified=bool(row[8]),
        stale=bool(row[9]), created_at=row[10], updated_at=row[11],
    )


class ProjectMemoryStore:
    """Workspace-isolated memory store over a sqlite3 path, connection or storage object.

    ``database`` may be a filesystem path (an application-data database, never a project
    folder), an open ``sqlite3.Connection``, a ``DesktopStorage`` or an object exposing a
    connection as ``connection``. It uses DesktopStorage's schema-v2 table and trigger-maintained
    FTS index, so every form can share one database. A ``DesktopStorage`` supplies the locking and
    transaction boundary; writes on a borrowed connection nest in the caller's transaction.
    """

    def __init__(self, database: "str | Path | sqlite3.Connection | object") -> None:
        self._lock = threading.RLock()
        self._owns_connection = False
        self._storage = None
        if isinstance(database, (str, Path)):
            if str(database) != ":memory:":
                Path(database).parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(database), check_same_thread=False, timeout=10)
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._owns_connection = True
        elif isinstance(database, sqlite3.Connection):
            self._conn = database
        elif callable(getattr(database, "write_transaction", None)) and callable(
            getattr(database, "read_connection", None)
        ):
            self._storage = database
            with database.read_connection() as conn:
                self._conn = conn
        else:
            conn = getattr(database, "connection", None)
            if not isinstance(conn, sqlite3.Connection) and callable(conn):
                conn = conn()
            if not isinstance(conn, sqlite3.Connection):
                raise TypeError(
                    "database must be a path, sqlite3.Connection, DesktopStorage or expose .connection"
                )
            self._conn = conn
        try:
            self._ensure_schema()
        except sqlite3.OperationalError as exc:
            if self._owns_connection:
                self._conn.close()
            raise RuntimeError(f"SQLite FTS5 is required for project memory: {exc}") from exc

    def close(self) -> None:
        if self._owns_connection:
            with self._lock:
                self._conn.close()

    # -- transactions ------------------------------------------------------------------

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        if self._storage is not None:
            with self._storage.read_connection() as conn:
                yield conn
        else:
            with self._lock:
                yield self._conn

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """Atomic write that never commits or rolls back a caller's enclosing transaction."""
        if self._storage is not None:
            with self._storage.write_transaction() as conn:
                yield conn
            return
        with self._lock:
            conn = self._conn
            if conn.in_transaction:
                conn.execute("SAVEPOINT project_memory_write")
                try:
                    yield conn
                    conn.execute("RELEASE project_memory_write")
                except BaseException:
                    conn.execute("ROLLBACK TO project_memory_write")
                    conn.execute("RELEASE project_memory_write")
                    raise
            else:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise

    def _ensure_schema(self) -> None:
        from .storage import MIGRATIONS

        fts_statements = MIGRATIONS[2][:-1]
        with self._read() as conn:
            objects = {
                row[0]: (row[1], " ".join((row[2] or "").split()))
                for row in conn.execute("SELECT name, type, sql FROM sqlite_schema")
            }
        canonical = {
            name: " ".join(statement.split())
            for (name, _), statement in zip(_FTS_OBJECTS, fts_statements)
        }
        has_table = objects.get("project_memory", ("", ""))[0] == "table"
        healthy = has_table and all(
            objects.get(name) == (kind, canonical[name]) for name, kind in _FTS_OBJECTS
        )
        if healthy:
            return
        with self._write() as conn:
            conn.execute(_TABLE)
            conn.execute(_INDEX)
            for name, kind in reversed(_FTS_OBJECTS):
                conn.execute(f"DROP {kind.upper()} IF EXISTS {name}")
            for statement in MIGRATIONS[2]:
                conn.execute(statement)

    def close(self) -> None:
        if self._owns_connection:
            with self._lock:
                self._conn.close()

    # -- admission ---------------------------------------------------------------------

    def record_user_decision(
        self,
        workspace_id: str,
        title: str,
        content: str,
        *,
        source_path: str | Path | None = None,
        workspace_root: str | Path | None = None,
    ) -> ProjectMemoryEntry:
        """Store an explicit user preference/architectural decision (always verified)."""
        workspace_id = _require_id(workspace_id, "workspace_id")
        title = _clean_text(title, "title")
        content = _clean_text(content, "content")
        rel_path: str | None = None
        sha: str | None = None
        if source_path is not None:
            if workspace_root is None:
                raise ValueError("workspace_root is required when source_path is given")
            target, rel_path = _resolve_in_root(workspace_root, source_path)
            sha = _file_sha256(target)
            if sha is None:
                raise ValueError("source_path must be an existing file")
        return self._upsert(
            workspace_id, "decision", title, content, SOURCE_USER_DECISION, rel_path, sha,
        )

    def promote_verified_fact(
        self,
        workspace_id: str,
        workspace_root: str | Path,
        *,
        kind: str,
        title: str,
        content: str,
        source_path: str | Path,
        verification_passed: bool,
        executed_checks_count: int,
    ) -> ProjectMemoryEntry:
        """Promote a fact only after a verification that actually executed at least one check."""
        if verification_passed is not True:
            raise ValueError("cannot promote a fact without a passed verification")
        if type(executed_checks_count) is not int or executed_checks_count <= 0:
            raise ValueError("cannot promote a fact without executed verification checks")
        workspace_id = _require_id(workspace_id, "workspace_id")
        kind = _clean_text(kind, "kind")
        title = _clean_text(title, "title")
        content = _clean_text(content, "content")
        target, rel_path = _resolve_in_root(workspace_root, source_path)
        sha = _file_sha256(target)
        if sha is None:
            raise ValueError("source_path must be an existing file")
        return self._upsert(workspace_id, kind, title, content, SOURCE_VERIFIED_FACT, rel_path, sha)

    def _upsert(
        self, workspace_id: str, kind: str, title: str, content: str, source_type: str,
        source_path: str | None, source_sha256: str | None,
    ) -> ProjectMemoryEntry:
        now = _now()
        with self._write() as conn:
            row = conn.execute(
                "SELECT memory_id, created_at FROM project_memory WHERE workspace_id = ? "
                "AND source_type = ? AND kind = ? AND title = ? AND COALESCE(source_path, '') = ?",
                (workspace_id, source_type, kind, title, source_path or ""),
            ).fetchone()
            if row is None:
                memory_id, created_at = f"mem_{uuid.uuid4().hex}", now
                conn.execute(
                    f"INSERT INTO project_memory ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?)",
                    (memory_id, workspace_id, kind, title, content, source_type, source_path,
                     source_sha256, created_at, now),
                )
            else:
                memory_id, created_at = row[0], row[1]
                conn.execute(
                    "UPDATE project_memory SET content = ?, source_sha256 = ?, verified = 1, "
                    "stale = 0, updated_at = ? WHERE memory_id = ? AND workspace_id = ?",
                    (content, source_sha256, now, memory_id, workspace_id),
                )
            stored = conn.execute(
                f"SELECT {_COLUMNS} FROM project_memory WHERE memory_id = ? AND workspace_id = ?",
                (memory_id, workspace_id),
            ).fetchone()
        return _entry(stored)

    # -- freshness ---------------------------------------------------------------------

    def _refresh_freshness(self, workspace_id: str, workspace_root: str | Path) -> None:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT memory_id, source_path, source_sha256 FROM project_memory "
                "WHERE workspace_id = ? AND stale = 0 AND source_path IS NOT NULL "
                "AND source_sha256 IS NOT NULL",
                (workspace_id,),
            ).fetchall()
        outdated = []
        for memory_id, source_path, source_sha in rows:
            try:
                target, _ = _resolve_in_root(workspace_root, source_path)
                current = _file_sha256(target)
            except (ValueError, OSError):
                current = None
            if current != source_sha:
                outdated.append((memory_id, source_sha))
        if not outdated:
            return
        with self._write() as conn:
            for memory_id, source_sha in outdated:
                # Compare-and-set: a concurrent re-verification with a new hash must win.
                conn.execute(
                    "UPDATE project_memory SET stale = 1, updated_at = ? "
                    "WHERE memory_id = ? AND workspace_id = ? AND stale = 0 AND source_sha256 = ?",
                    (_now(), memory_id, workspace_id, source_sha),
                )

    # -- reads -------------------------------------------------------------------------

    def list_entries(
        self,
        workspace_id: str,
        *,
        workspace_root: str | Path | None = None,
        include_stale: bool = False,
    ) -> list[ProjectMemoryEntry]:
        """List a workspace's entries, newest first; stale ones only when requested."""
        workspace_id = _require_id(workspace_id, "workspace_id")
        if workspace_root is not None:
            self._refresh_freshness(workspace_id, workspace_root)
        sql = f"SELECT {_COLUMNS} FROM project_memory WHERE workspace_id = ?"
        if not include_stale:
            sql += " AND stale = 0"
        sql += " ORDER BY updated_at DESC, memory_id"
        with self._read() as conn:
            return [_entry(row) for row in conn.execute(sql, (workspace_id,)).fetchall()]

    def retrieve_for_prompt(
        self,
        workspace_id: str,
        query: str,
        *,
        workspace_root: str | Path | None = None,
        limit: int = 5,
    ) -> list[ProjectMemoryEntry]:
        """Return the best fresh, verified entries of this workspace for a prompt (bm25-ranked)."""
        workspace_id = _require_id(workspace_id, "workspace_id")
        if limit <= 0:
            return []
        if workspace_root is not None:
            self._refresh_freshness(workspace_id, workspace_root)
        match = fts_match_query(query)
        if not match:
            return []
        with self._read() as conn:
            rows = conn.execute(
                f"SELECT {', '.join('p.' + c.strip() for c in _COLUMNS.split(','))} "
                "FROM project_memory_fts JOIN project_memory AS p ON p.rowid = project_memory_fts.rowid "
                "WHERE project_memory_fts MATCH ? AND p.workspace_id = ? "
                "AND p.stale = 0 AND p.verified = 1 ORDER BY bm25(project_memory_fts) LIMIT ?",
                (match, workspace_id, limit),
            ).fetchall()
        return [_entry(row) for row in rows]

    # -- user control ------------------------------------------------------------------

    def delete_entry(self, workspace_id: str, memory_id: str) -> bool:
        workspace_id = _require_id(workspace_id, "workspace_id")
        with self._write() as conn:
            cursor = conn.execute(
                "DELETE FROM project_memory WHERE workspace_id = ? AND memory_id = ?",
                (workspace_id, memory_id),
            )
        return cursor.rowcount > 0

    def clear_workspace_memory(self, workspace_id: str) -> int:
        workspace_id = _require_id(workspace_id, "workspace_id")
        with self._write() as conn:
            cursor = conn.execute("DELETE FROM project_memory WHERE workspace_id = ?", (workspace_id,))
        return cursor.rowcount
