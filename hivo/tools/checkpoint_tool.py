"""Workspace checkpoint and deterministic 1-step rollback tool: ``checkpoint``."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from typing import Any

from .base import (
    ERR_INFRA,
    ERR_NOT_FOUND,
    ERR_ORACLE_LOCKED,
    ERR_PATH_SECURITY,
    ERR_TOOL_SCHEMA,
    GitignoreMatcher,
    ToolContext,
    ToolSpec,
    atomic_write_bytes,
    effective_scratch_dir,
    err_result,
    is_path_within_allowed,
    is_protected_path,
    is_secret_path,
    load_gitignore_matcher,
    ok_result,
)

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_CHUNK_SIZE = 65536
_MANIFEST_VERSION = 2
_HARD_IGNORES = GitignoreMatcher(())


@dataclass
class _WorkspaceScan:
    files: list[dict[str, Any]] = field(default_factory=list)
    directories: set[Path] = field(default_factory=set)
    excluded: set[Path] = field(default_factory=set)
    preserved: set[Path] = field(default_factory=set)
    incomplete: bool = False


@dataclass(frozen=True)
class _CheckpointScope:
    directories: frozenset[Path]
    excluded: frozenset[Path]

    def might_have_existed(self, path: Path) -> bool:
        return path in self.directories or path in self.excluded or any(
            parent in self.excluded for parent in path.parents
        )


def _hash_file_streaming(file_path: Path) -> tuple[str, int]:
    hasher = hashlib.sha256()
    total_size = 0
    with file_path.open("rb") as fh:
        while True:
            chunk = fh.read(_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
            total_size += len(chunk)
    return hasher.hexdigest(), total_size


def _copy_file_atomic(src_path: Path, dst_path: Path) -> None:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    tmp_file = None
    try:
        tmp_file = tempfile.NamedTemporaryFile(
            mode="wb",
            dir=dst_path.parent,
            prefix=".tmp_cp_",
            delete=False,
        )
        tmp_path = Path(tmp_file.name)
        with src_path.open("rb") as src_fh:
            shutil.copyfileobj(src_fh, tmp_file, length=_CHUNK_SIZE)
        tmp_file.flush()
        os.fsync(tmp_file.fileno())
        tmp_file.close()
        tmp_file = None
        os.replace(tmp_path, dst_path)
        tmp_path = None
    finally:
        if tmp_file is not None:
            try:
                tmp_file.close()
            except OSError:
                pass
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _checkpoints_root(ctx: ToolContext) -> Path:
    return effective_scratch_dir(ctx) / "checkpoints"


def _compute_tree_hash(entries: list[dict[str, Any]]) -> str:
    sorted_entries = sorted(entries, key=lambda item: item["path"])
    payload = "\n".join(f"{item['path']}:{item['sha256']}" for item in sorted_entries).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _scope_hash(coverage: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(coverage, sort_keys=True).encode("utf-8")).hexdigest()


def _relative_path(value: Any) -> Path:
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError("Invalid checkpoint path.")
    path = Path(value)
    if not path.parts or path.anchor or ".." in path.parts or path.as_posix() != value:
        raise ValueError("Invalid checkpoint path.")
    return path


def _read_manifest_entries(manifest: Any) -> tuple[dict[Path, dict[str, Any]], _CheckpointScope | None]:
    if not isinstance(manifest, dict):
        raise ValueError("Invalid checkpoint manifest.")
    version = manifest.get("format_version", 1)
    if type(version) is not int or version not in (1, _MANIFEST_VERSION):
        raise ValueError("Unsupported checkpoint format.")
    files = manifest.get("files")
    if not isinstance(files, list):
        raise ValueError("Missing checkpoint file list.")
    entries: dict[Path, dict[str, Any]] = {}
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("Invalid checkpoint file entry.")
        rel = _relative_path(item.get("path"))
        digest = item.get("sha256")
        if rel in entries or not isinstance(digest, str) or _SHA256_RE.fullmatch(digest) is None:
            raise ValueError("Invalid checkpoint file entry.")
        entries[rel] = item
    if _compute_tree_hash(files) != manifest.get("tree_hash"):
        raise ValueError("Checkpoint file list does not match its tree hash.")

    if version == 1:
        # Absence from the old file list is not proof of absence from disk.
        return entries, None
    coverage = manifest.get("coverage")
    if (
        not isinstance(coverage, dict)
        or not isinstance(coverage.get("directories"), list)
        or not isinstance(coverage.get("excluded"), list)
        or _scope_hash(coverage) != manifest.get("coverage_hash")
    ):
        raise ValueError("Missing or invalid checkpoint scan coverage.")
    scope = _CheckpointScope(
        directories=frozenset(_relative_path(item) for item in coverage["directories"]),
        excluded=frozenset(_relative_path(item) for item in coverage["excluded"]),
    )
    if any(scope.might_have_existed(rel) for rel in entries):
        raise ValueError("Checkpoint coverage conflicts with its file list.")
    return entries, scope


def _snapshot_workspace_files(
    ctx: ToolContext,
    *,
    scope: _CheckpointScope | None = None,
) -> _WorkspaceScan:
    matcher = load_gitignore_matcher(ctx.workspace_root)
    scan = _WorkspaceScan()

    def on_walk_error(exc: OSError) -> None:
        if exc.filename is None:
            raise exc
        scan.excluded.add(Path(exc.filename).relative_to(ctx.workspace_root))
        scan.incomplete = True

    def include(path: Path, rel: Path, *, is_dir: bool) -> bool:
        name = rel.as_posix()
        if (
            matcher.is_ignored(name, is_dir=is_dir)
            or (ctx.block_secret_files and is_secret_path(name))
            or not is_path_within_allowed(path, ctx, allow_ancestor=is_dir)
        ):
            scan.excluded.add(rel)
            return False
        if scope is not None and (rel in scope.excluded or (not is_dir and rel in scope.directories)):
            scan.preserved.add(rel)
            return False
        try:
            info = path.lstat()
        except OSError:
            scan.excluded.add(rel)
            scan.incomplete = True
            return False
        regular = stat.S_ISDIR(info.st_mode) if is_dir else stat.S_ISREG(info.st_mode)
        if not regular or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            scan.excluded.add(rel)
            return False
        return True

    for root, dirs, filenames in os.walk(ctx.workspace_root, onerror=on_walk_error):
        root_path = Path(root)
        kept_dirs: list[str] = []
        for dirname in sorted(dirs):
            path = root_path / dirname
            rel = path.relative_to(ctx.workspace_root)
            if include(path, rel, is_dir=True):
                scan.directories.add(rel)
                kept_dirs.append(dirname)
        dirs[:] = kept_dirs

        for fname in sorted(filenames):
            path = root_path / fname
            rel = path.relative_to(ctx.workspace_root)
            if not include(path, rel, is_dir=False):
                continue
            try:
                sha, size = _hash_file_streaming(path)
            except OSError:
                scan.excluded.add(rel)
                scan.incomplete = True
                continue
            scan.files.append({
                "path": rel.as_posix(),
                "sha256": sha,
                "size": size,
            })
    scan.files.sort(key=lambda item: item["path"])
    return scan


def _read_git_head(workspace_root: Path) -> str | None:
    if not (workspace_root / ".git").exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=workspace_root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            return proc.stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None
    return None


def _evict_new_pycache(
    target: Path,
    ctx: ToolContext,
    scope: _CheckpointScope | None,
    deleted_paths: list[str],
) -> None:
    if scope is None or target.suffix.casefold() != ".py":
        return
    cache_dir = target.parent / "__pycache__"
    if scope.might_have_existed(cache_dir.relative_to(ctx.workspace_root)):
        return
    try:
        if cache_dir.resolve() != cache_dir:
            return
        for pyc in cache_dir.iterdir():
            rel = pyc.relative_to(ctx.workspace_root).as_posix()
            if (
                pyc.name.startswith(f"{target.stem}.")
                and pyc.suffix == ".pyc"
                and stat.S_ISREG(pyc.lstat().st_mode)
                and is_path_within_allowed(pyc, ctx)
                and not is_protected_path(rel, ctx)
            ):
                pyc.unlink()
                deleted_paths.append(rel)
    except OSError:
        pass


def _handle_checkpoint(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    action: str = args["action"]
    raw_id: str = (args.get("checkpoint_id", "") or "").strip()
    root = _checkpoints_root(ctx)
    blobs_dir = root / "blobs"
    manifests_dir = root / "manifests"

    if action == "list":
        if not manifests_dir.is_dir():
            return ok_result({"checkpoints": [], "count": 0})
        listed: list[dict[str, Any]] = []
        for mfile in sorted(manifests_dir.glob("*.json")):
            try:
                data = json.loads(mfile.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or not isinstance(data.get("files"), list):
                    continue
                listed.append({
                    "checkpoint_id": data.get("checkpoint_id"),
                    "created_at": data.get("created_at"),
                    "tree_hash": data.get("tree_hash"),
                    "file_count": len(data["files"]),
                    "git_head": data.get("git_head"),
                })
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
        listed.sort(key=lambda item: str(item.get("created_at") or ""))
        return ok_result({"checkpoints": listed, "count": len(listed)})

    if action == "create":
        blobs_dir.mkdir(parents=True, exist_ok=True)
        manifests_dir.mkdir(parents=True, exist_ok=True)

        if raw_id:
            cp_id = _SAFE_ID_RE.sub("_", raw_id).strip("._-")
            if not cp_id:
                return err_result(
                    "Invalid checkpoint_id.",
                    error_code=ERR_TOOL_SCHEMA,
                    hint="Provide alphanumeric characters in checkpoint_id or omit it for an auto-generated ID.",
                )
        else:
            existing = list(manifests_dir.glob("*.json"))
            cp_id = f"cp_{len(existing) + 1:03d}"
            while (manifests_dir / f"{cp_id}.json").exists():
                cp_id += "_n"

        scan = _snapshot_workspace_files(ctx)
        if Path(".") in scan.excluded:
            return err_result(
                "Could not scan the checkpoint workspace.",
                error_code=ERR_INFRA,
                hint="Check the workspace directory and its permissions before creating a checkpoint.",
            )
        for item in scan.files:
            blob_path = blobs_dir / item["sha256"]
            if not blob_path.exists():
                _copy_file_atomic(ctx.workspace_root / item["path"], blob_path)

        tree_hash = _compute_tree_hash(scan.files)
        coverage = {
            "directories": sorted(path.as_posix() for path in scan.directories),
            "excluded": sorted(path.as_posix() for path in scan.excluded),
        }
        manifest = {
            "format_version": _MANIFEST_VERSION,
            "checkpoint_id": cp_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "git_head": _read_git_head(ctx.workspace_root),
            "tree_hash": tree_hash,
            "files": scan.files,
            "coverage": coverage,
            "coverage_hash": _scope_hash(coverage),
        }
        atomic_write_bytes(
            manifests_dir / f"{cp_id}.json",
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"),
        )
        return ok_result({
            "action": "create",
            "checkpoint_id": cp_id,
            "tree_hash": tree_hash,
            "file_count": len(scan.files),
            "git_head": manifest["git_head"],
        })

    # rollback
    if not raw_id:
        return err_result(
            "Parameter 'checkpoint_id' is required for action='rollback'.",
            error_code=ERR_TOOL_SCHEMA,
            hint="Call checkpoint(action='list') to see available checkpoint IDs.",
        )

    cp_id = _SAFE_ID_RE.sub("_", raw_id).strip("._-")
    manifest_path = manifests_dir / f"{cp_id}.json"
    if not manifest_path.is_file():
        return err_result(
            f"Checkpoint '{raw_id}' does not exist.",
            error_code=ERR_NOT_FOUND,
            hint="Call checkpoint(action='list') to inspect valid checkpoint IDs.",
        )

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        snap_entries, scope = _read_manifest_entries(manifest)
    except (OSError, ValueError) as exc:
        return err_result(
            f"Could not read checkpoint '{cp_id}': {exc}.",
            error_code=ERR_INFRA,
            hint="Create a fresh checkpoint or inspect scratch storage.",
        )

    current = _snapshot_workspace_files(ctx, scope=scope)
    current_entries = {Path(item["path"]): item for item in current.files}

    # Validate the complete plan before changing workspace files.
    to_restore: list[tuple[Path, Path]] = []
    for rel, snap_item in sorted(snap_entries.items(), key=lambda entry: entry[1]["path"]):
        target = ctx.workspace_root / rel
        name = snap_item["path"]
        if (
            _HARD_IGNORES.is_ignored(name, is_dir=False)
            or (ctx.block_secret_files and is_secret_path(name))
            or not is_path_within_allowed(target, ctx)
            or target.resolve() != target
        ):
            return err_result(
                f"Rollback cannot access checkpoint path '{name}' under current workspace policy.",
                error_code=ERR_PATH_SECURITY,
                hint="Use a checkpoint without fenced, secret, or redirected paths.",
            )
        cur_item = current_entries.get(rel)
        if cur_item is not None:
            current_hash = cur_item["sha256"]
        else:
            try:
                info = target.lstat()
            except FileNotFoundError:
                current_hash = None
            else:
                if not stat.S_ISREG(info.st_mode):
                    return err_result(
                        f"Rollback target '{name}' is not a regular file.",
                        error_code=ERR_PATH_SECURITY,
                        hint="Move the conflicting path aside before retrying rollback.",
                    )
                current_hash, _ = _hash_file_streaming(target)
        if current_hash == snap_item["sha256"]:
            continue
        if is_protected_path(name, ctx):
            return err_result(
                f"Rollback cannot modify oracle-locked path '{name}'.",
                error_code=ERR_ORACLE_LOCKED,
                hint="Protected files cannot be altered by rollback.",
            )
        blob_path = blobs_dir / snap_item["sha256"]
        if not blob_path.is_file() or _hash_file_streaming(blob_path)[0] != snap_item["sha256"]:
            return err_result(
                f"Missing or invalid blob for '{name}' in checkpoint '{cp_id}'.",
                error_code=ERR_INFRA,
                hint="Check checkpoint storage integrity before retrying rollback.",
            )
        to_restore.append((rel, blob_path))

    to_delete: list[Path] = []
    skipped_deletions = current.preserved
    for rel in sorted(current_entries, key=Path.as_posix):
        if rel in snap_entries:
            continue
        if scope is None or scope.might_have_existed(rel):
            skipped_deletions.add(rel)
            continue
        name = rel.as_posix()
        if is_protected_path(name, ctx):
            return err_result(
                f"Rollback cannot delete oracle-locked path '{name}'.",
                error_code=ERR_ORACLE_LOCKED,
                hint="Protected files cannot be removed by rollback.",
            )
        to_delete.append(rel)

    restored_paths: list[str] = []
    deleted_paths: list[str] = []
    for rel, blob_path in to_restore:
        target = ctx.workspace_root / rel
        _copy_file_atomic(blob_path, target)
        _evict_new_pycache(target, ctx, scope, deleted_paths)
        restored_paths.append(rel.as_posix())

    for rel in to_delete:
        target = ctx.workspace_root / rel
        try:
            regular = stat.S_ISREG(target.lstat().st_mode)
        except FileNotFoundError:
            continue
        if not regular or target.resolve() != target:
            skipped_deletions.add(rel)
            continue
        target.unlink()
        deleted_paths.append(rel.as_posix())
        _evict_new_pycache(target, ctx, scope, deleted_paths)
        for parent in target.parents:
            if parent == ctx.workspace_root:
                break
            parent_rel = parent.relative_to(ctx.workspace_root)
            if (
                scope is None
                or scope.might_have_existed(parent_rel)
                or not is_path_within_allowed(parent, ctx)
                or is_protected_path(parent_rel.as_posix(), ctx)
            ):
                break
            try:
                parent.rmdir()
            except OSError:
                break

    after = _snapshot_workspace_files(ctx, scope=scope)
    after_tree_hash = _compute_tree_hash(after.files)
    skipped_deletions.update(after.preserved)
    skipped_deletions.update(Path(item["path"]) for item in after.files if Path(item["path"]) not in snap_entries)

    return ok_result({
        "action": "rollback",
        "checkpoint_id": cp_id,
        "restored_files": restored_paths,
        "deleted_files": sorted(deleted_paths),
        "skipped_deletions": sorted(path.as_posix() for path in skipped_deletions),
        "deletion_scope": "checkpoint_coverage" if scope is not None else "restore_only",
        "exact_match_scope": "checkpoint_visible_files",
        "tree_hash": after_tree_hash,
        "expected_tree_hash": manifest.get("tree_hash"),
        "exact_match": not after.incomplete and after_tree_hash == manifest.get("tree_hash"),
    })


CHECKPOINT_SPEC = ToolSpec(
    name="checkpoint",
    description=(
        "Create external workspace snapshots and perform deterministic 1-step rollback "
        "(stored outside the repository). Rollback removes only in-scope files known to be new, "
        "and reports exact match for the checkpoint-visible file tree, not the whole workspace. "
        "Legacy snapshots restore recorded files without deleting others."
    ),
    effect="control",
    model_tier="orchestrator_only",
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["create", "rollback", "list"],
                "description": "Checkpoint operation: create a snapshot, rollback to one, or list snapshots.",
            },
            "checkpoint_id": {
                "type": "string",
                "default": "",
                "description": "Optional identifier for create; required for rollback.",
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    handler=_handle_checkpoint,
)
