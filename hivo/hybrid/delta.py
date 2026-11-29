"""Compute worker changes from scoped filesystem snapshots, not tool reports."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
import difflib
import json
from pathlib import Path
import re
import stat


_NON_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


@dataclass(frozen=True)
class WorkerDelta:
    """Physical changes and the character count of their unclipped diff."""

    modified_files: tuple[str, ...]
    unified_diff: str
    truncated: bool
    original_chars: int


def _read_target(path: Path, name: str) -> bytes | None:
    try:
        resolved = path.resolve()
    except RuntimeError as exc:
        raise ValueError(f"Cannot resolve snapshot target {name!r}") from exc
    if resolved != path:
        raise ValueError(f"Snapshot target {name!r} no longer resolves to its original path")
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise OSError(f"Snapshot target {name!r} is not a regular file")
    return path.read_bytes()


def _decode_text(content: bytes | None) -> str | None:
    try:
        decoded = (content or b"").decode("utf-8")
    except UnicodeDecodeError:
        return None
    return None if _NON_TEXT.search(decoded) else decoded


def _lf_lines(text: str) -> list[str]:
    # Unified diffs delimit lines with LF; keep CR and other separators in the data.
    parts = text.split("\n")
    return [part + "\n" for part in parts[:-1]] + (parts[-1:] if parts[-1] else [])


def _diff_label(prefix: str, name: str, content: bytes | None) -> str:
    if content is None:
        return "/dev/null"
    label = f"{prefix}/{name}"
    return label if name.isprintable() and '"' not in name and "\\" not in name else json.dumps(label)


def _diff_parts(name: str, before: bytes | None, after: bytes | None) -> Iterator[str]:
    old_label = _diff_label("a", name, before)
    new_label = _diff_label("b", name, after)
    old_text = _decode_text(before)
    new_text = _decode_text(after)
    if old_text is not None and new_text is not None and (old_text or new_text):
        for line in difflib.unified_diff(
            _lf_lines(old_text), _lf_lines(new_text), fromfile=old_label, tofile=new_label, n=2
        ):
            yield line
            if not line.endswith("\n"):
                yield "\n\\ No newline at end of file\n"
        return

    yield f"--- {old_label}\n+++ {new_label}\n"
    if old_text is None or new_text is None:
        yield f"Binary files {old_label} and {new_label} differ\n"
    else:
        yield "Empty file created\n" if before is None else "Empty file deleted\n"


def compute_worker_delta(
    target_snapshot: Mapping[Path, bytes | None],
    workspace_root: Path,
    *,
    max_chars: int,
) -> WorkerDelta:
    """Compare snapshotted bytes (or ``None`` for absence) with current disk state.

    Keys are canonical absolute or workspace-relative file paths. Invalid paths
    and limits raise ``ValueError``; filesystem errors propagate. The cap applies
    to the entire diff (including any marker), not to the changed path list or
    the original size. A zero cap can still report a nonempty delta via metadata.
    """
    if not isinstance(max_chars, int) or max_chars < 0:
        raise ValueError("max_chars must be a nonnegative integer")
    root = workspace_root.resolve(strict=True)
    if not stat.S_ISDIR(root.stat().st_mode):
        raise NotADirectoryError("Workspace root is not a directory")

    targets: dict[Path, bytes | None] = {}
    for target, before in target_snapshot.items():
        path = root / target
        if not path.is_relative_to(root):
            raise ValueError("Snapshot target is outside the workspace")
        relative = path.relative_to(root)
        if not relative.parts or ".." in relative.parts:
            raise ValueError("Snapshot target must be a canonical path to a file")
        if relative in targets:
            raise ValueError(f"Duplicate snapshot target {relative.as_posix()!r}")
        targets[relative] = before

    modified: list[str] = []
    prefix: list[str] = []
    original_chars = 0
    for relative in sorted(targets, key=Path.as_posix):
        name = relative.as_posix()
        before = targets[relative]
        after = _read_target(root / relative, name)
        if before == after:
            continue
        modified.append(name)
        for part in _diff_parts(name, before, after):
            remaining = max_chars - original_chars
            if remaining > 0:
                prefix.append(part[:remaining])
            original_chars += len(part)

    diff = "".join(prefix)
    truncated = original_chars > max_chars
    if truncated:
        marker = f"\n... [unified_diff truncated from {original_chars} chars]"
        if len(marker) > max_chars:
            marker = "\u2026" if max_chars else ""
        diff = diff[:max_chars - len(marker)] + marker
    return WorkerDelta(tuple(modified), diff, truncated, original_chars)
