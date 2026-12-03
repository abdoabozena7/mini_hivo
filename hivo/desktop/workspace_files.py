"""Workspace path policy, bounded reads, and preview file types."""

from __future__ import annotations

from collections.abc import Iterator
import ntpath
import os
from pathlib import Path, PureWindowsPath
import stat

from hivo.tools.base import is_secret_path

from .runtime_common import ServiceError


_MAX_FILE = 8 * 1024 * 1024
_SKIP = frozenset({".git", ".scratch", ".venv", ".ssh", ".aws", "node_modules", "__pycache__", ".pytest_cache"})
_WEB = frozenset({".html", ".htm", ".css", ".js", ".mjs"})
_MIME = {
    ".htm": "text/html; charset=utf-8", ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
    ".svg": "image/svg+xml", ".gif": "image/gif", ".ico": "image/x-icon", ".woff": "font/woff", ".woff2": "font/woff2",
}


def _path(root: Path, raw: str, *, allow_root: bool = False) -> Path:
    """Resolve a workspace-relative path without accepting links or protected names."""
    if allow_root and raw in {"", "."}:
        return root
    if not isinstance(raw, str) or not raw or len(raw) > 1024 or PureWindowsPath(raw).anchor:
        raise ServiceError(403, "Use a workspace-relative file path.")
    parts = raw.replace("\\", "/").split("/")
    if any(
        not part or part in {".", ".."} or part.casefold() in _SKIP
        or any(ord(char) < 32 or char in '<>:"|?*' for char in part)
        or getattr(ntpath, "isreserved", lambda p: p.endswith((".", " ")) or PureWindowsPath(p).is_reserved())(part)
        for part in parts
    ) or is_secret_path("/".join(parts)):
        raise ServiceError(403, "The path is outside the accessible workspace file scope.")
    candidate = root.joinpath(*parts)
    try:
        resolved = candidate.resolve()
        if resolved != candidate:
            raise ServiceError(403, "Linked workspace paths are not allowed.")
    except (OSError, RuntimeError) as exc:
        if isinstance(exc, ServiceError):
            raise
        raise ServiceError(403, "The workspace path cannot be resolved safely.") from None
    return resolved


def _read(path: Path) -> bytes | None:
    """Read a bounded regular file, detecting replacements or edits during the read."""
    def stamp(info: os.stat_result) -> tuple:
        return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or path.resolve() != path:
        raise ServiceError(403, "Only regular workspace files can be accessed.")
    if info.st_size > _MAX_FILE:
        raise ServiceError(413, "Workspace file is too large.")
    with path.open("rb") as stream:
        if stamp(os.fstat(stream.fileno()))[:-1] != stamp(info)[:-1]:
            raise ServiceError(409, "The file changed while being opened.")
        data = stream.read(_MAX_FILE + 1)
    if len(data) > _MAX_FILE or path.resolve() != path or stamp(path.lstat()) != stamp(info):
        raise ServiceError(409, "The file changed while being read.")
    return data


def _walk(root: Path) -> Iterator[tuple[str, Path, bool]]:
    """Yield accessible files and directories without descending into excluded trees."""
    for directory, dirs, names in os.walk(root, followlinks=False):
        folder = Path(directory)
        allowed = []
        for entries, is_dir in ((sorted(dirs), True), (sorted(names), False)):
            for name in entries:
                raw = (folder / name).relative_to(root).as_posix()
                try:
                    item = _path(root, raw)
                    mode = item.lstat().st_mode
                    if is_dir and stat.S_ISDIR(mode):
                        allowed.append(name)
                    elif is_dir or not stat.S_ISREG(mode):
                        continue
                    yield raw, item, is_dir
                except (OSError, ServiceError):
                    continue
        dirs[:] = allowed
