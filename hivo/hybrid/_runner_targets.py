"""Exact-byte snapshots of worker targets and attributable restoration for the hybrid runner."""

from __future__ import annotations

from dataclasses import dataclass
from os import stat_result
from pathlib import Path
import stat
from typing import Any, Callable, Mapping

from hivo.tools.base import atomic_write_bytes


@dataclass(frozen=True)
class _TargetState:
    data: bytes | None
    stamp: tuple[int, ...] | None


def _file_stamp(info: stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read_target_state(path: Path) -> _TargetState:
    if path.resolve() != path:
        raise OSError("The exact snapshot target no longer resolves to itself.")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return _TargetState(None, None)
    if not stat.S_ISREG(info.st_mode):
        raise OSError("A snapshot target must be an absent path or a regular file.")
    stamp = _file_stamp(info)
    data = path.read_bytes()
    if path.resolve() != path or _file_stamp(path.lstat()) != stamp:
        raise OSError("The exact target changed while being read.")
    return _TargetState(data, stamp)


def _restore_targets(
    snapshot: Mapping[Path, _TargetState],
    owned: Mapping[Path, _TargetState],
    writer_fn: Callable[[Path, bytes], Any] | None = None,
) -> tuple[bool, str | None]:
    """Restore worker-attributable targets to their snapshot bytes; other changes are never overwritten.

    Targets that cannot be restored exactly are counted in the returned failure message.
    ``writer_fn`` defaults to ``atomic_write_bytes``. ``runner`` passes its own binding at call time, so a
    substitute installed on ``hivo.hybrid.runner`` still intercepts rollback writes.
    """
    write = writer_fn if writer_fn is not None else atomic_write_bytes
    restored = False
    failures = 0
    for target, before in snapshot.items():
        try:
            current = _read_target_state(target)
            if current.data == before.data:
                continue
            if current != owned.get(target):
                raise OSError("The current target is not attributable to the worker.")
            if before.data is None:
                target.unlink()
            else:
                write(target, before.data)
            if _read_target_state(target).data != before.data:
                raise OSError("Restored bytes do not match the snapshot.")
            restored = True
        except (OSError, RuntimeError, ValueError, KeyboardInterrupt):
            failures += 1
    return restored and failures == 0, f"Could not restore {failures} exact target file(s)." if failures else None
