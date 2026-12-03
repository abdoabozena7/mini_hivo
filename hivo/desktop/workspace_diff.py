"""Git-independent workspace snapshots, run diffs, and byte preservation checks."""

from __future__ import annotations

import difflib
import hashlib
import os
import re
import stat
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePath

from .protocol import DiffFileState, FileDiffRecord, sha256_hex

_SKIP_NAMES = frozenset({".git", "node_modules", ".venv", "__pycache__", "target", "dist"})
_PREVIEW_BYTES = 256 * 1024
_CHUNK_BYTES = 1024 * 1024
_BINARY_CONTROL = re.compile(rb"[\x00-\x08\x0e-\x1f\x7f]")


@dataclass(frozen=True)
class FileDigestEntry:
    """Byte identity and optional complete text; link entries describe their target name."""

    size: int
    sha256: str
    text_preview: str | None = field(default=None, compare=False)
    is_link: bool = False


@dataclass(frozen=True)
class PreservationVerdict:
    """Sorted differences outside the caller's exact allowed-path set."""

    modified_paths: tuple[str, ...]
    deleted_paths: tuple[str, ...]
    unexpected_added_paths: tuple[str, ...]

    @property
    def passed(self) -> bool:
        return not (self.modified_paths or self.deleted_paths or self.unexpected_added_paths)


def _text_preview(data: bytes) -> str | None:
    if _BINARY_CONTROL.search(data):
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _digest_file(path: Path) -> FileDigestEntry:
    with path.open("rb") as stream:
        initial = stream.read(_PREVIEW_BYTES + 1)
        size = len(initial)
        if size <= _PREVIEW_BYTES:
            return FileDigestEntry(size, sha256_hex(initial), _text_preview(initial))

        digest = hashlib.sha256(initial)
        while chunk := stream.read(_CHUNK_BYTES):
            digest.update(chunk)
            size += len(chunk)
        return FileDigestEntry(size, digest.hexdigest())


def capture_workspace_manifest(workspace_root: Path) -> dict[str, FileDigestEntry]:
    """Hash regular files and record links without following them.

    Keys are sorted, workspace-relative POSIX paths, irrespective of Git status.
    This is an observation, not an atomic filesystem snapshot. Scan errors
    propagate rather than allowing a partial scan to prove preservation.
    """
    manifest: dict[str, FileDigestEntry] = {}
    pending = [workspace_root]
    while pending:
        with os.scandir(pending.pop()) as directory:
            for entry in directory:
                if os.path.normcase(entry.name) in _SKIP_NAMES:
                    continue
                info = entry.stat(follow_symlinks=False)
                path = Path(entry.path)
                key = path.relative_to(workspace_root).as_posix()
                is_junction = getattr(info, "st_reparse_tag", 0) == stat.IO_REPARSE_TAG_MOUNT_POINT
                if stat.S_ISLNK(info.st_mode) or is_junction:
                    target = os.fsencode(os.readlink(path))
                    manifest[key] = FileDigestEntry(len(target), sha256_hex(target), is_link=True)
                elif stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif stat.S_ISREG(info.st_mode):
                    manifest[key] = _digest_file(path)
    return dict(sorted(manifest.items()))


def _changed_paths(before: Mapping[str, FileDigestEntry], after: Mapping[str, FileDigestEntry]) -> list[str]:
    return sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))


def detect_external_changes(
    previous_manifest: Mapping[str, FileDigestEntry], workspace_root: Path,
) -> list[str]:
    """Find sorted additions, edits, and deletions since a previous observation."""
    return _changed_paths(previous_manifest, capture_workspace_manifest(workspace_root))


class WorkspaceSnapshotter:
    """Stateless entry points for capturing and comparing workspace snapshots."""

    capture_workspace_manifest = staticmethod(capture_workspace_manifest)
    detect_external_changes = staticmethod(detect_external_changes)


def _path_key(path: str) -> str:
    relative = PurePath(path)
    if relative.anchor or not relative.parts or ".." in relative.parts or "\0" in path:
        raise ValueError(f"Expected a workspace-relative file path, got {path!r}")
    return relative.as_posix()


def _sha256(entry: FileDigestEntry | None) -> str | None:
    return entry.sha256 if entry is not None else None


def _diff_lines(text: str) -> list[str]:
    *lines, last = text.split("\n")
    return [line + "\n" for line in lines] + ([last] if last else [])


def _unified_diff(path: str, before: FileDigestEntry | None, after: FileDigestEntry | None) -> str | None:
    old_text = before.text_preview if before is not None else ""
    new_text = after.text_preview if after is not None else ""
    if old_text is None or new_text is None:
        return None

    fromfile = f"a/{path}" if before is not None else "/dev/null"
    tofile = f"b/{path}" if after is not None else "/dev/null"
    lines = difflib.unified_diff(_diff_lines(old_text), _diff_lines(new_text), fromfile, tofile)
    patch = "".join(line if line.endswith("\n") else f"{line}\n\\ No newline at end of file\n" for line in lines)
    return patch or f"--- {fromfile}\n+++ {tofile}\n"


@dataclass(frozen=True)
class _FileProgress:
    state: DiffFileState
    agent_post_sha256: str | None = None


class RunDiffTracker:
    """Track disk diffs and verifier results against a fixed run baseline."""

    detect_external_changes = staticmethod(detect_external_changes)

    def __init__(self, baseline_manifest: Mapping[str, FileDigestEntry]) -> None:
        self._baseline = dict(baseline_manifest)
        self._progress: dict[str, _FileProgress] = {}

    def mark_proposed(self, path: str) -> None:
        """Record an initial proposal without invalidating evidence from a prior write."""
        self._progress.setdefault(_path_key(path), _FileProgress("proposed"))

    def mark_written(self, path: str, agent_post_sha256: str | None) -> None:
        """Record a journaled regular-file write (or a deletion with a null digest)."""
        if agent_post_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", agent_post_sha256):
            raise ValueError("agent_post_sha256 must be a lowercase SHA-256 digest or None")
        self._progress[_path_key(path)] = _FileProgress("written", agent_post_sha256)

    def mark_verified(self, path: str, verified_sha256: str | None) -> bool:
        """Accept a passing independent verifier's result only for the recorded write."""
        key = _path_key(path)
        progress = self._progress.get(key)
        if progress is None or progress.state not in ("written", "verified"):
            return False
        if verified_sha256 != progress.agent_post_sha256:
            return False
        self._progress[key] = _FileProgress("verified", progress.agent_post_sha256)
        return True

    def mark_conflict(self, path: str) -> None:
        """Record a conflict reported by the write journal."""
        self._progress[_path_key(path)] = _FileProgress("conflict")

    def get_file_state(self, path: str) -> DiffFileState | None:
        """Return the last observed state, including proposals without a disk diff."""
        progress = self._progress.get(_path_key(path))
        return progress.state if progress is not None else None

    def compute_file_diffs(self, workspace_root: Path) -> list[FileDiffRecord]:
        """Recheck write digests and report only actual changes from the baseline.

        Binary and oversized entries have digests but no text patch.
        """
        current = capture_workspace_manifest(workspace_root)
        for path, progress in self._progress.items():
            if progress.state not in ("written", "verified"):
                continue
            after = current.get(path)
            if (after is not None and after.is_link) or _sha256(after) != progress.agent_post_sha256:
                # An observed external edit invalidates the receipt even if the bytes return later.
                self._progress[path] = _FileProgress("user_modified", progress.agent_post_sha256)

        diffs = []
        for path in _changed_paths(self._baseline, current):
            before, after = self._baseline.get(path), current.get(path)
            progress = self._progress.get(path)
            if progress is None or progress.state == "proposed":
                progress = self._progress[path] = _FileProgress("user_modified")
            change_type = "added" if before is None else "deleted" if after is None else "modified"
            diffs.append(FileDiffRecord(
                path=path,
                state=progress.state,
                change_type=change_type,
                unified_diff=_unified_diff(path, before, after),
                pre_sha256=_sha256(before),
                post_sha256=_sha256(after),
                verified=progress.state == "verified",
            ))
        return diffs

    def verify_unowned_files_preserved(
        self, workspace_root: Path, allowed_modified_paths: Iterable[str],
    ) -> PreservationVerdict:
        """Check that only explicitly allowed paths were added, edited, or removed."""
        allowed = {_path_key(path) for path in allowed_modified_paths}
        current = capture_workspace_manifest(workspace_root)
        modified, deleted, added = [], [], []
        for path in _changed_paths(self._baseline, current):
            if path in allowed:
                continue
            if path not in self._baseline:
                added.append(path)
            elif path not in current:
                deleted.append(path)
            else:
                modified.append(path)
        return PreservationVerdict(tuple(modified), tuple(deleted), tuple(added))
