"""Opt-in, workspace-scoped management of non-interactive background commands."""

from __future__ import annotations

import atexit
from dataclasses import dataclass, field
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
from threading import Event, Lock, Thread
from time import monotonic, sleep
from typing import Any, BinaryIO
from uuid import uuid4

from . import exec_tool
from .base import (
    ERR_COMMAND_REFUSED,
    ERR_INFRA,
    ERR_INVALID_TARGET,
    ERR_NOT_FOUND,
    ERR_PATH_SECURITY,
    ERR_TOOL_SCHEMA,
    ToolContext,
    ToolSpec,
    effective_scratch_dir,
    err_result,
    ok_result,
    resolve_workspace_path,
)


def _scratch_log_dir(ctx: ToolContext) -> Path:
    scratch = effective_scratch_dir(ctx)
    logs = scratch / "tool_logs"
    if logs.is_relative_to(ctx.workspace_root) or logs.resolve() != logs:
        raise OSError("tool_logs must be in an external, non-redirected scratch directory")
    return logs


def _on_path(name: str, env: dict[str, str]) -> str:
    search_path = os.pathsep.join(p for p in os.get_exec_path(env) if Path(p).is_absolute())
    executable = shutil.which(name, path=search_path)
    if not executable or not Path(executable).is_absolute():
        raise OSError(f"{name!r} is not available on PATH")
    if os.name == "nt" and Path(executable).suffix.lower() not in {".exe", ".com"}:
        raise OSError(f"{name!r} must resolve to a native executable, not a shell script")
    return executable


@dataclass
class _OwnedProcess:
    process: subprocess.Popen[bytes]
    job: exec_tool._WindowsJob | None = None

    def launcher_exited(self) -> bool:
        if self.job is not None:
            return self.process.poll() is not None
        # Observe exit without reaping: the launcher PID pins the process group ID.
        return os.waitid(os.P_PID, self.process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None

    def finish(self) -> int:
        deadline = monotonic() + exec_tool._CLEANUP_GRACE_SEC
        if self.job is not None:
            if not self.job.is_empty() and not self.job.terminate() and not self.job.is_empty():
                raise OSError("could not terminate the managed Job Object")
        elif os.name != "nt" and self.process.returncode is None:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        exit_code = self.process.wait(timeout=max(0.0, deadline - monotonic()))
        if self.job is not None:
            while not self.job.is_empty():
                if monotonic() >= deadline:
                    raise OSError("managed Job Object did not empty after termination")
                sleep(0.01)
            self.job.close()
            self.job = None
        return exit_code


def _launch_owned(
    argv: list[str],
    cwd: Path,
    env: dict[str, str],
    *,
    stdout: int | BinaryIO,
    stderr: int,
    executable: str | None = None,
) -> _OwnedProcess:
    windows = os.name == "nt"
    process = subprocess.Popen(
        argv,
        executable=executable,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        shell=False,
        start_new_session=not windows,
        creationflags=exec_tool._CREATE_SUSPENDED if windows else 0,
    )
    owned = _OwnedProcess(process)
    if windows:
        job = owned.job = exec_tool._WindowsJob(process)
        try:
            if not job._assigned:
                raise OSError("could not assign the suspended launcher to a Job Object")
            exec_tool._resume_windows_process(process)
        except OSError:
            try:
                if job._assigned:
                    owned.finish()
                else:
                    process.kill()
                    process.wait(timeout=exec_tool._CLEANUP_GRACE_SEC)
            finally:
                if owned.job is not None:
                    job.close()
                for pipe in (process.stdout, process.stderr):
                    if pipe is not None:
                        pipe.close()
            raise
    return owned


def _command_args(command: str, ctx: ToolContext) -> tuple[list[str] | None, dict[str, Any] | None]:
    try:
        argv, reason = exec_tool._validate_command(command, ctx.workspace_root, ctx)
        if argv is not None and "&" in command:
            # Reuse the platform lexer to reject a lone unquoted ampersand as well as &&.
            probe = command.replace("&", "&&")
            if os.name == "nt":
                exec_tool._split_windows_command(probe)
            elif exec_tool._find_unquoted_shell_token(probe):
                raise ValueError("unquoted shell composition token '&' is not allowed")
        if argv is not None and argv[0] != sys.executable and Path(argv[0]).name != argv[0]:
            raise ValueError("use an allowlisted executable name, not an executable path")
    except (OSError, RuntimeError, ValueError) as exc:
        argv, reason = None, str(exc)
    if argv is None:
        return None, err_result(
            f"Command refused: {reason}.",
            error_code=ERR_COMMAND_REFUSED,
            hint="Call manage_process(action='start', command='python script.py') with an allowlisted command and safe arguments.",
        )

    for token in argv[1:]:
        value = exec_tool._strip_outer_quotes(token.partition("=")[2]) if token.startswith("-") else token
        if not value or "://" in value:
            continue
        candidate = Path(value)
        guard_value = value
        if os.name == "nt":
            # Apply path policy to the base file as well as to its NTFS stream spellings.
            parts = candidate.parts[bool(candidate.anchor):]
            base_parts = tuple(part if part == ".." else part.split(":", 1)[0].rstrip(" .") for part in parts)
            if base_parts != parts:
                guard_value = str(Path(candidate.anchor, *base_parts))
        try:
            candidate = ctx.workspace_root / candidate
            path_like = bool(
                candidate.suffix or "/" in value or "\\" in value or candidate.exists() or candidate.is_symlink()
            )
            if path_like and value != value.strip():
                raise ValueError("a path argument contains ambiguous outer whitespace")
            _, _, error = resolve_workspace_path(
                guard_value, ctx, allow_root=True, check_allowed=path_like, for_mutation=True,
            )
        except (OSError, RuntimeError, ValueError):
            return None, err_result(
                "A command argument could not be resolved safely.",
                error_code=ERR_PATH_SECURITY,
                hint="Use ordinary workspace-relative paths for file arguments.",
            )
        if error is not None:
            return None, error
    return argv, None


def _scope(ctx: ToolContext) -> tuple[Any, ...]:
    return (
        ctx.workspace_root, effective_scratch_dir(ctx), ctx.allowed_paths, ctx.protected_paths,
        ctx.block_secret_files, ctx.allowed_commands,
    )


@dataclass
class _ManagedProcess:
    process_id: str
    owner: tuple[Any, ...]
    pid: int
    owned: _OwnedProcess | None
    log: Path
    log_stat: os.stat_result
    deadline: float
    done: Event = field(default_factory=Event)
    status: str = "running"
    exit_code: int | None = None

    @property
    def log_path(self) -> str:
        return f"@scratch/tool_logs/{self.log.name}"

    def snapshot(self) -> dict[str, Any]:
        return {
            "process_id": self.process_id,
            "pid": self.pid,
            "status": self.status,
            "running": not self.done.is_set(),
            "exit_code": self.exit_code,
            "log_path": self.log_path,
        }

    def finish(self, status: str) -> None:
        if self.owned is not None:
            self.exit_code = self.owned.finish()
            self.owned = None
            self.status = status
            self.done.set()

    def refresh(self) -> None:
        if self.owned is not None:
            if self.owned.launcher_exited():
                self.finish("exited")
            elif monotonic() >= self.deadline:
                self.finish("timed_out")


def _log_tail(record: _ManagedProcess, max_lines: int, max_chars: int) -> tuple[str, bool]:
    if record.log.resolve() != record.log:
        raise OSError("the managed log was redirected")
    with record.log.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not os.path.samestat(info, record.log_stat):
            raise OSError("the managed log was replaced")
        end = stream.seek(0, os.SEEK_END)
        start = max(0, end - (4 * max_chars + 4))
        stream.seek(start)
        text = stream.read(end - start).decode("utf-8", errors="replace")
    lines = text.splitlines(keepends=True)
    tail = "".join(lines[-max_lines:])
    truncated = start > 0 or len(lines) > max_lines or len(tail) > max_chars
    return (tail[-max_chars:] if max_chars else ""), truncated


class ProcessManager:
    """Own allowlisted commands and their trees; call ``close_all`` at session teardown.

    A command's tree is stopped on launcher exit, timeout, or explicit teardown.
    Argument checks are not a sandbox for the code run by an allowlisted program.
    """

    def __init__(self, max_concurrent: int = 4) -> None:
        if type(max_concurrent) is not int or max_concurrent < 1:
            raise ValueError("max_concurrent must be a positive integer")
        self._max_concurrent = max_concurrent
        self._lock = Lock()
        self._records: dict[str, _ManagedProcess] = {}

    def _watch(self, record: _ManagedProcess) -> None:
        while not record.done.wait(min(0.05, max(0, record.deadline - monotonic()))):
            with self._lock:
                try:
                    record.refresh()
                except (OSError, subprocess.SubprocessError):
                    # Leave it owned so a later stop/close_all can retry teardown.
                    return

    def _start(self, command: str, ctx: ToolContext, owner: tuple[Any, ...]) -> dict[str, Any]:
        if not command.strip():
            return err_result(
                "A command is required to start a managed process.",
                error_code=ERR_TOOL_SCHEMA,
                hint="Call manage_process(action='start', command='python script.py').",
            )
        if not ctx.workspace_root.is_dir():
            return err_result(
                "The workspace root is not an existing directory.",
                error_code=ERR_INVALID_TARGET,
                hint="Select an existing workspace before calling manage_process(action='start').",
            )
        argv, error = _command_args(command, ctx)
        if error is not None:
            return error
        assert argv is not None
        for record in self._records.values():
            record.refresh()
        if sum(not record.done.is_set() for record in self._records.values()) >= self._max_concurrent:
            return err_result(
                "The managed process limit has been reached.",
                error_code=ERR_INVALID_TARGET,
                hint="Call manage_process(action='list'), then stop an active process before retrying.",
            )
        if os.name != "nt" and not hasattr(os, "waitid"):
            raise OSError("this POSIX host does not support safe process-group exit observation")
        env = exec_tool.build_sanitized_env()
        executable = sys.executable if argv[0] == sys.executable else _on_path(argv[0], env)
        process_id = uuid4().hex
        log = _scratch_log_dir(ctx) / f"{process_id}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        output = log.open("xb")
        try:
            with output:
                identity = os.fstat(output.fileno())
                owned = _launch_owned(
                    argv, ctx.workspace_root, env, stdout=output, stderr=subprocess.STDOUT, executable=executable,
                )
        except (OSError, subprocess.SubprocessError):
            log.unlink(missing_ok=True)
            raise
        record = _ManagedProcess(
            process_id, owner, owned.process.pid, owned, log, identity, monotonic() + max(1, ctx.timeout_sec),
        )
        self._records[process_id] = record
        try:
            Thread(target=self._watch, args=(record,), daemon=True).start()
        except RuntimeError as exc:
            record.finish("stopped")
            raise OSError("could not start the managed process watchdog") from exc
        return ok_result(record.snapshot())

    def close_all(self) -> None:
        """Terminate every owned tree; keep logs and permit retries on cleanup failures."""
        errors: list[Exception] = []
        with self._lock:
            for record in self._records.values():
                try:
                    record.finish("stopped")
                except (OSError, subprocess.SubprocessError) as exc:
                    errors.append(exc)
        if errors:
            raise OSError(f"could not stop {len(errors)} managed process tree(s)") from errors[0]

    def _handle(self, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        action = args["action"]
        process_id = args.get("process_id", "")
        owner = _scope(ctx)
        try:
            with self._lock:
                if action == "start":
                    return self._start(args.get("command", ""), ctx, owner)
                if action == "list":
                    records = [record for record in self._records.values() if record.owner == owner]
                    for record in records:
                        record.refresh()
                    records.sort(key=lambda record: record.done.is_set())
                    limit = max(0, ctx.max_list_entries)
                    truncated = len(records) > limit
                    return ok_result(
                        {"processes": [record.snapshot() for record in records[:limit]]},
                        truncated=truncated,
                        hint="Call manage_process(action='status', process_id=...) for a known ID." if truncated else None,
                    )
                if not process_id.strip():
                    return err_result(
                        f"A process_id is required for {action!r}.",
                        error_code=ERR_TOOL_SCHEMA,
                        hint="Call manage_process(action='list') to obtain a process_id, then retry.",
                    )
                record = self._records.get(process_id)
                if record is None or record.owner != owner:
                    return err_result(
                        "No managed process with that ID is available in this workspace context.",
                        error_code=ERR_NOT_FOUND,
                        hint="Call manage_process(action='list') and use one of its process_id values.",
                    )
                record.refresh()
                if action == "stop":
                    record.finish("stopped")
                if action == "logs":
                    output, truncated = _log_tail(record, args.get("max_lines", 100), max(0, ctx.max_output_chars))
                    return ok_result(
                        {"process_id": process_id, "output": output, "log_path": record.log_path},
                        truncated=truncated,
                        hint=f"Read the full log with read_file(path={record.log_path!r})." if truncated else None,
                    )
                return ok_result(record.snapshot())
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            return err_result(
                f"Managed process {action!r} failed: {exc}.",
                error_code=ERR_INFRA,
                hint="Check the executable, external scratch directory and process permissions; then retry.",
            )


def make_manage_process_spec(manager: ProcessManager | None = None) -> ToolSpec:
    """Create an opt-in tool; supply a manager to explicitly control its lifetime."""
    manager = manager if manager is not None else ProcessManager()
    return ToolSpec(
        name="manage_process",
        description="Start, inspect, read logs from, or stop owned background commands in the workspace.",
        effect="exec",
        model_tier="orchestrator_only",
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["start", "status", "logs", "stop", "list"]},
                "command": {"type": "string", "default": ""},
                "process_id": {"type": "string", "default": ""},
                "max_lines": {"type": "integer", "minimum": 1, "default": 100},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        handler=manager._handle,
    )


_DEFAULT_MANAGER = ProcessManager()
atexit.register(_DEFAULT_MANAGER.close_all)
MANAGE_PROCESS_SPEC = make_manage_process_spec(_DEFAULT_MANAGER)
