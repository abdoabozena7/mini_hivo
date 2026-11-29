"""Capture replayable benchmark artifacts from a Git working tree."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory

_REPOSITORY_ENV = {
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_DIR", "GIT_GRAFT_FILE",
    "GIT_IMPLICIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX",
    "GIT_REPLACE_REF_BASE", "GIT_SHALLOW_FILE", "GIT_WORK_TREE",
}


def _git(
    repo_dir: Path, env: dict[str, str], *args: str, data: bytes = b"",
) -> bytes:
    try:
        proc = subprocess.run(
            [
                "git", "--no-pager",
                "-c", f"core.hooksPath={os.devnull}",
                "-c", "core.fsmonitor=false",
                "-c", "core.splitIndex=false",
                "-c", "core.sparseCheckout=false",
                *args,
            ],
            cwd=repo_dir, env=env, input=data, capture_output=True, timeout=120,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"git {args[0]} failed: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {args[0]} failed (exit {proc.returncode}): {detail}")
    return proc.stdout


def _worktree_mode(repo_dir: Path, path: bytes) -> int | None:
    *parents, filename = os.fsdecode(path).split("/")
    try:
        directory = repo_dir
        for parent in parents:
            directory /= parent
            if not stat.S_ISDIR(directory.lstat().st_mode):
                return None
        return (directory / filename).lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return None


def _seed_index(repo_dir: Path, env: dict[str, str], baseline: str) -> bytes:
    entries: dict[bytes, bytes] = {}
    for record in _git(repo_dir, env, "ls-files", "-v", "--stage", "-z").split(b"\0"):
        if not record:
            continue
        flag, entry = record[:1], record[2:]
        metadata, path = entry.split(b"\t", 1)
        if not metadata.endswith(b" 0"):
            raise RuntimeError("Cannot capture a workspace with unmerged index entries")
        if flag.upper() == b"S" and _worktree_mode(repo_dir, path) is None:
            raise RuntimeError("Cannot capture a workspace with missing skip-worktree files")
        entries[path] = entry

    ignore_case = _git(repo_dir, env, "config", "--type=bool", "--default=false", "--get", "core.ignoreCase")
    staged_spellings = {os.fsdecode(path).lower() for path in entries} if ignore_case == b"true\n" else set()
    # Keep baseline-tracked files in scope even after a staged removal untracks them,
    # but not as duplicate paths when a staged rename changes only their spelling.
    for entry in _git(repo_dir, env, "ls-tree", "-r", "-z", baseline).split(b"\0"):
        if not entry:
            continue
        metadata, path = entry.split(b"\t", 1)
        if path not in entries and os.fsdecode(path).lower() not in staged_spellings:
            mode = _worktree_mode(repo_dir, path)
            if mode is not None and (not stat.S_ISDIR(mode) or metadata.startswith(b"160000 ")):
                entries[path] = entry
    return b"".join(entry + b"\0" for entry in entries.values())


def capture_workspace_patch(repo_dir: Path, baseline_sha: str) -> bytes:
    """Return a binary-capable Git patch from a baseline commit to the final worktree.

    Use Git's staging semantics (including attributes and ignored untracked
    files), retaining staged paths and modes where the worktree does not change
    them. Return ``b""`` only for a valid, unchanged snapshot. Raise
    ``RuntimeError`` for an unavailable or incomplete capture.
    """
    env = {key: value for key, value in os.environ.items() if key.upper() not in _REPOSITORY_ENV}
    env.update(
        GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0",
    )
    if _git(repo_dir, env, "rev-parse", "--show-prefix", "--is-inside-work-tree") != b"\ntrue\n":
        raise RuntimeError("Patch capture requires the root of a Git working tree")
    baseline = _git(
        repo_dir, env, "rev-parse", "--verify", "--end-of-options", f"{baseline_sha}^{{commit}}",
    ).strip().decode("ascii")
    git_dir = Path(os.fsdecode(_git(repo_dir, env, "rev-parse", "--absolute-git-dir").removesuffix(b"\n")))
    objects = os.fsdecode(
        _git(repo_dir, env, "rev-parse", "--path-format=absolute", "--git-path", "objects").removesuffix(b"\n"),
    )
    try:
        seed = _seed_index(repo_dir, env, baseline)
        with TemporaryDirectory(prefix="hivo-patch-", dir=git_dir) as name:
            scratch = Path(name)
            scratch_objects = scratch / "objects"
            scratch_objects.mkdir()
            # Quarantine both index and newly staged objects; read old objects via Git alternates.
            env.update(
                GIT_INDEX_FILE=str(scratch / "index"),
                GIT_OBJECT_DIRECTORY=str(scratch_objects),
                GIT_ALTERNATE_OBJECT_DIRECTORIES='"' + objects.replace("\\", "\\\\").replace('"', '\\"') + '"',
            )
            _git(repo_dir, env, "update-index", "--add", "--replace", "-z", "--index-info", data=seed)
            _git(repo_dir, env, "add", "-A", "--", ".")
            return _git(
                repo_dir, env, "diff", "--cached", "--binary", "--full-index", "--find-renames=50%",
                "--no-color", "--no-ext-diff", "--no-textconv", "--no-relative",
                "--ignore-submodules=none", "--submodule=short", "--src-prefix=a/", "--dst-prefix=b/",
                baseline, "--",
            )
    except OSError as exc:
        raise RuntimeError(f"Cannot capture workspace patch: {exc}") from exc
