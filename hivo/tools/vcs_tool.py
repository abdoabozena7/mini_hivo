"""Opt-in Git inspection tools. Status overflow is reported via a scratch hint."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import json
import os
from pathlib import Path
import subprocess
from time import monotonic
from typing import Any
from uuid import uuid4

from . import exec_tool
from .base import (
    ERR_COMMAND_TIMEOUT,
    ERR_INFRA,
    ERR_INVALID_TARGET,
    ERR_PATH_SECURITY,
    ToolContext,
    ToolSpec,
    atomic_write_bytes,
    err_result,
    is_path_within_allowed,
    is_secret_path,
    ok_result,
    resolve_workspace_path,
)
from .process_tool import _launch_owned, _on_path, _scratch_log_dir


class _GitError(Exception):
    def __init__(self, message: str, code: str = ERR_INVALID_TARGET) -> None:
        super().__init__(message)
        self.code = code


class _Git:
    def __init__(self, ctx: ToolContext) -> None:
        self.cwd = ctx.workspace_root
        self.deadline = monotonic() + max(1, ctx.timeout_sec)
        if not (self.cwd / ".git").exists():
            raise _GitError("The workspace root is not a Git worktree.")
        self.env = {
            key: value for key, value in exec_tool.build_sanitized_env().items()
            if not key.upper().startswith("GIT_")
        }
        self.env.update(
            GIT_CEILING_DIRECTORIES=str(self.cwd.parent),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_TERMINAL_PROMPT="0",
            GIT_WORK_TREE=str(self.cwd),
            LC_ALL="C",
        )
        self.executable = _on_path("git", self.env)
        # Git can run local clean/process filters even for a status or a name-only diff.
        filters = self.run(
            "config", "--null", "--name-only", "--get-regexp", r"^filter\..*\.(clean|process|required)$",
            allow_no_match=True,
        )
        settings = {"core.fsmonitor": "false"}
        for raw in filters.split(b"\0"):
            if raw:
                key = raw.decode("utf-8")
                settings[key] = "false" if key.endswith(".required") else ""
        self.env["GIT_CONFIG_COUNT"] = str(len(settings))
        for index, (key, value) in enumerate(settings.items()):
            self.env[f"GIT_CONFIG_KEY_{index}"] = key
            self.env[f"GIT_CONFIG_VALUE_{index}"] = value

    def run(self, *args: str, allow_no_match: bool = False) -> bytes:
        argv = ["git", "--no-optional-locks", *args]
        if monotonic() >= self.deadline:
            raise subprocess.TimeoutExpired(argv, 0)
        owned = _launch_owned(
            argv, self.cwd, self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, executable=self.executable,
        )
        proc = owned.process
        try:
            communicate = exec_tool._WindowsOutput(proc).communicate if os.name == "nt" else proc.communicate
            stdout, stderr = communicate(timeout=max(0.0, self.deadline - monotonic()))
        finally:
            try:
                owned.finish()
            finally:
                for pipe in (proc.stdout, proc.stderr):
                    if pipe is not None:
                        pipe.close()
        if proc.returncode != 0 and not (allow_no_match and proc.returncode == 1):
            if b"not a git repository" in stderr:
                raise _GitError("The workspace root is not a Git worktree.")
            raise _GitError(f"Git inspection failed (exit code {proc.returncode}).", ERR_INFRA)
        return stdout


def _visible(raw_path: bytes, ctx: ToolContext) -> bool:
    try:
        path = os.fsdecode(raw_path)
        resolved = (ctx.workspace_root / path).resolve()
        relative = resolved.relative_to(ctx.workspace_root).as_posix()
        return is_path_within_allowed(resolved, ctx) and not (
            ctx.block_secret_files and (is_secret_path(path) or is_secret_path(relative))
        )
    except (OSError, RuntimeError, ValueError):
        return False


def _offload(name: str, extension: str, data: bytes, ctx: ToolContext) -> str:
    filename = f"{name}_{uuid4().hex}.{extension}"
    atomic_write_bytes(_scratch_log_dir(ctx) / filename, data)
    return f"@scratch/tool_logs/{filename}"


def _status(args: dict[str, Any], ctx: ToolContext, git: _Git, scope: list[str]) -> dict[str, Any]:
    raw = git.run(
        "status", "--porcelain=v1", "-z", "-b",
        "--untracked-files=all" if args.get("include_untracked", True) else "--untracked-files=no",
        "--ignore-submodules=dirty", "--", *scope,
    )
    records = iter(raw.split(b"\0"))
    header = next(records)
    if not header.startswith(b"## "):
        raise _GitError("Git status did not return a branch header.", ERR_INFRA)
    branch = header[3:].decode("utf-8", errors="replace")
    branch = branch.removeprefix("No commits yet on ").removeprefix("Initial commit on ").split("...", 1)[0]
    if branch == "HEAD (no branch)":
        branch = "HEAD"

    entries: list[dict[str, str]] = []
    for record in records:
        if not record:
            continue
        status, path = record[:2], record[3:]
        # In -z format the destination comes first, followed by a separate source record.
        source = next(records, b"") if b"R" in status or b"C" in status else None
        if path and _visible(path, ctx) and (source is None or (source and _visible(source, ctx))):
            entries.append({"path": path.decode("utf-8", errors="replace"), "status": status.decode("ascii")})

    clean = not entries
    chars = max(0, ctx.max_output_chars)
    visible_branch = branch[:chars]
    remaining = chars - len(visible_branch)
    visible: list[dict[str, str]] = []
    for entry in entries[:max(0, ctx.max_list_entries)]:
        cost = len(json.dumps(entry, ensure_ascii=False)) + 2
        if cost > remaining:
            break
        visible.append(entry)
        remaining -= cost
    truncated = len(visible) != len(entries) or visible_branch != branch
    hint = None
    if truncated:
        full = {"branch": branch, "entries": entries, "clean": clean, "truncated": False}
        log = _offload("git_status", "json", (json.dumps(full, ensure_ascii=False) + "\n").encode("utf-8"), ctx)
        hint = f"Read the full status with read_file(path={log!r})."
    return ok_result(
        {"branch": visible_branch, "entries": visible, "clean": clean, "truncated": truncated},
        truncated=truncated,
        hint=hint,
    )


def _exact_path_batches(paths: Iterator[bytes]) -> Iterator[list[str]]:
    batch: list[str] = []
    size = 0
    for path in paths:
        # Force an exact wildmatch; even a literal Git pathspec also matches a directory's descendants.
        pattern = "".join("\\" + ch if i == 0 or ch in "\\*?[]" else ch for i, ch in enumerate(os.fsdecode(path)))
        spec = ":(top,glob)" + pattern
        cost = 2 * len(os.fsencode(spec)) + 4
        if batch and size + cost > 16_000:
            yield batch
            batch, size = [], 0
        batch.append(spec)
        size += cost
    if batch:
        yield batch


def _diff(args: dict[str, Any], ctx: ToolContext, git: _Git, scope: list[str]) -> dict[str, Any]:
    flags = [
        "--no-pager", "diff", "--no-ext-diff", "--no-color", "--no-textconv", "--no-renames",
        "--ignore-submodules=dirty", "--submodule=short",
    ]
    if args.get("staged", False):
        flags.append("--staged")
    names = git.run(*flags, "--name-only", "-z", "--", *scope)
    paths = (name for name in names.split(b"\0") if name and _visible(name, ctx))
    raw = b"".join(git.run(*flags, "--patch", "--", *batch) for batch in _exact_path_batches(paths))
    if b"\0" in raw:
        raise _GitError("Git produced a binary patch, not a UTF-8 unified diff.")
    try:
        diff = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _GitError("Git produced a patch that is not valid UTF-8.") from exc

    end = min(len(diff), max(0, ctx.max_output_chars))
    start = 0
    for _ in range(args.get("max_lines", 200)):
        newline = diff.find("\n", start, end)
        if newline < 0:
            break
        start = newline + 1
    else:
        end = start
    truncated = end < len(diff)
    log = _offload("get_diff", "diff", raw, ctx) if truncated else None
    return ok_result(
        {"unified_diff": diff[:end], "diff_truncated": truncated, "diff_original_chars": len(diff), "log_path": log},
        truncated=truncated,
        hint=f"Read the full diff with read_file(path={log!r})." if log else None,
    )


def _git_handler(
    name: str,
    inspect: Callable[[dict[str, Any], ToolContext, _Git, list[str]], dict[str, Any]],
) -> Callable[[dict[str, Any], ToolContext], dict[str, Any]]:
    def handle(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        path = args.get("path", ".")
        if ctx.block_secret_files and is_secret_path(path.strip()):
            return err_result(
                "Access to that secret/credential path is blocked.",
                error_code=ERR_PATH_SECURITY,
                hint=f"Retry {name}(path='.') to inspect non-secret changes.",
            )
        try:
            _, relative, error = resolve_workspace_path(path, ctx, allow_root=True, allow_ancestor_fence=True)
            if error is not None:
                return error
            scope = [] if relative == "." else [f":(top,literal){relative}"]
            return inspect(args, ctx, _Git(ctx), scope)
        except _GitError as exc:
            return err_result(
                str(exc), error_code=exc.code,
                hint=f"Select the root of a readable Git worktree and retry {name} with a UTF-8 text path.",
            )
        except subprocess.TimeoutExpired:
            return err_result(
                f"Git inspection timed out after {max(1, ctx.timeout_sec)}s.",
                error_code=ERR_COMMAND_TIMEOUT,
                hint=f"Retry {name}(path=...) with a narrower path.",
            )
        except (OSError, RuntimeError, ValueError) as exc:
            return err_result(
                f"Git inspection failed: {exc}.", error_code=ERR_INFRA,
                hint=f"Check Git, the workspace path, and external scratch storage before retrying {name}.",
            )

    return handle


GIT_STATUS_SPEC = ToolSpec(
    name="git_status",
    description="Inspect the current Git branch and workspace changes, excluding blocked paths.",
    effect="read",
    model_tier="orchestrator_only",
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "default": "."},
            "include_untracked": {"type": "boolean", "default": True},
        },
        "additionalProperties": False,
    },
    handler=_git_handler("git_status", _status),
)

GET_DIFF_SPEC = ToolSpec(
    name="get_diff",
    description="Inspect a bounded unified diff of unstaged or staged changes, excluding blocked paths.",
    effect="read",
    model_tier="orchestrator_only",
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "default": ""},
            "staged": {"type": "boolean", "default": False},
            "max_lines": {"type": "integer", "minimum": 1, "default": 200},
        },
        "additionalProperties": False,
    },
    handler=_git_handler("get_diff", _diff),
)
