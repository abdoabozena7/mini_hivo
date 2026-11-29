"""Subprocess execution tool unit: ``run_command``."""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
from time import monotonic, sleep
from typing import Any, BinaryIO, Mapping
import uuid

from .base import (
    ERR_COMMAND_REFUSED,
    ERR_COMMAND_TIMEOUT,
    ERR_INFRA,
    ERR_INVALID_TARGET,
    ToolContext,
    ToolSpec,
    atomic_write_bytes,
    effective_scratch_dir,
    err_result,
    is_secret_path,
    ok_result,
    resolve_workspace_path,
)

DEFAULT_ALLOWED_COMMANDS: frozenset[str] = frozenset({
    "python",
    "python3",
    "py",
    "pytest",
    "ruff",
    "mypy",
    "flake8",
    "node",
    "npm",
    "npx",
    "git",
    "g++",
    "clang++",
    "tsc",
    "cargo",
    "go",
})

_READ_ONLY_GIT_SUBCOMMANDS: frozenset[str] = frozenset({
    "status",
    "diff",
    "log",
    "show",
    "ls-files",
    "rev-parse",
    "branch",
})

_SECRET_ENV_EXACT: frozenset[str] = frozenset({
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "HF_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "DATABASE_URL",
})
_SECRET_ENV_SUFFIXES: tuple[str, ...] = (
    "_API_KEY",
    "_SECRET",
    "_SECRET_KEY",
    "_TOKEN",
    "_PASSWORD",
    "_PRIVATE_KEY",
)

_HEAD_LINES = 40
_TAIL_LINES = 60
_CLEANUP_GRACE_SEC = 2

if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    import msvcrt

    _CREATE_SUSPENDED = 0x00000004
    _JOB_BASIC_ACCOUNTING_INFORMATION = 1

    def _win_function(lib: ctypes.WinDLL, name: str, result: Any, *args: Any) -> Any:
        function = getattr(lib, name)
        function.restype = result
        function.argtypes = args
        return function

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _create_job = _win_function(_kernel32, "CreateJobObjectW", wintypes.HANDLE, wintypes.LPVOID, wintypes.LPCWSTR)
    _assign_job = _win_function(_kernel32, "AssignProcessToJobObject", wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE)
    _terminate_job = _win_function(_kernel32, "TerminateJobObject", wintypes.BOOL, wintypes.HANDLE, wintypes.UINT)
    _query_job = _win_function(
        _kernel32, "QueryInformationJobObject", wintypes.BOOL,
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, wintypes.LPDWORD,
    )
    _close_handle = _win_function(_kernel32, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
    _peek_pipe = _win_function(
        _kernel32, "PeekNamedPipe", wintypes.BOOL,
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPDWORD,
    )
    _nt_resume_process = _win_function(
        ctypes.WinDLL("ntdll"), "NtResumeProcess", wintypes.LONG, wintypes.HANDLE,
    )

    class _JobAccounting(ctypes.Structure):
        _fields_ = [
            ("time_totals", ctypes.c_longlong * 4),
            ("page_faults", wintypes.DWORD),
            ("total_processes", wintypes.DWORD),
            ("active_processes", wintypes.DWORD),
            ("terminated_processes", wintypes.DWORD),
        ]


def build_sanitized_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a non-interactive environment dict with host secrets scrubbed."""
    source = os.environ if base_env is None else base_env
    cleaned: dict[str, str] = {}
    for key, val in source.items():
        upper = key.upper()
        if upper in _SECRET_ENV_EXACT or upper.endswith(_SECRET_ENV_SUFFIXES):
            continue
        cleaned[key] = val

    cleaned["CI"] = "true"
    cleaned["GIT_PAGER"] = "cat"
    cleaned["PAGER"] = "cat"
    cleaned["GIT_TERMINAL_PROMPT"] = "0"
    cleaned["PIP_NO_INPUT"] = "1"
    cleaned["PYTHONUNBUFFERED"] = "1"
    cleaned["PYTHONIOENCODING"] = "utf-8"
    cleaned["PYTHONDONTWRITEBYTECODE"] = "1"
    return cleaned


def _shell_token_at(command: str, index: int) -> str | None:
    two = command[index : index + 2]
    if two in {"&&", "||", "$(", ">>", "<<"}:
        return two
    ch = command[index]
    return ch if ch in {";", "|", ">", "<", "`"} else None


def _find_unquoted_shell_token(command: str) -> str | None:
    """Detect shell composition/redirection tokens outside single/double quotes."""
    in_single = False
    in_double = False
    escaped = False
    n = len(command)
    i = 0
    while i < n:
        ch = command[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\" and in_double:
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if not in_single and not in_double:
            token = _shell_token_at(command, i)
            if token is not None:
                return token
        i += 1
    return None


def _split_windows_command(command: str) -> list[str]:
    """Split Windows argv and check shell tokens using the same quote state."""
    parts: list[str] = []
    arg: list[str] = []
    started = False
    quote: str | None = None
    i = 0
    while i < len(command):
        ch = command[i]
        if quote is None:
            if ch in " \t":
                if started:
                    parts.append("".join(arg))
                    arg.clear()
                    started = False
                i += 1
                continue
            shell_tok = _shell_token_at(command, i)
            if shell_tok is not None:
                raise ValueError(f"shell composition/redirection token '{shell_tok}' is not allowed")

        # Retain standalone single-quoted arguments in the tool's command syntax.
        if ch == "'" and (quote == "'" or not started):
            quote = None if quote == "'" else "'"
            started = True
            i += 1
            continue
        started = True

        if ch == "\\" and quote != "'":
            end = i + 1
            while end < len(command) and command[end] == "\\":
                end += 1
            if end == len(command) or command[end] != '"':
                arg.append(command[i:end])
                i = end
                continue
            # Only backslashes immediately preceding a double quote are escapes.
            count = end - i
            arg.append("\\" * (count // 2))
            if count % 2:
                arg.append('"')
                i = end + 1
                continue
            i = end
            ch = '"'

        if ch == '"' and quote != "'":
            if quote == '"' and command[i + 1 : i + 2] == '"':
                arg.append('"')
                i += 2
                continue
            quote = None if quote == '"' else '"'
        else:
            arg.append(ch)
        i += 1

    if quote is not None:
        raise ValueError("unclosed quote")
    if started:
        parts.append("".join(arg))
    return parts


def _strip_outer_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'"}:
        return token[1:-1]
    return token


def _validate_arg_path_and_secret(
    tok: str,
    resolved_cwd: Path,
    ctx: ToolContext,
) -> str | None:
    if not tok or "://" in tok:
        return None
    candidate = Path(tok)
    looks_like_path = (
        candidate.is_absolute()
        or ".." in candidate.parts
        or "/" in tok
        or "\\" in tok
    )
    resolved_arg: Path | None = None
    try:
        resolved_arg = (
            candidate.resolve()
            if candidate.is_absolute()
            else (resolved_cwd / candidate).resolve()
        )
    except OSError:
        if looks_like_path:
            return f"could not resolve path argument: {tok}"

    if looks_like_path:
        assert resolved_arg is not None
        if not resolved_arg.is_relative_to(ctx.workspace_root):
            return f"path argument escapes the workspace: {tok}"

    if ctx.block_secret_files:
        if is_secret_path(tok):
            return f"secret file argument '{tok}' is blocked by workspace policy"
        if resolved_arg is not None and resolved_arg.is_relative_to(ctx.workspace_root):
            rel_posix = resolved_arg.relative_to(ctx.workspace_root).as_posix()
            if is_secret_path(rel_posix):
                return f"secret file argument '{tok}' is blocked by workspace policy"
    return None


def _validate_command(
    command: str,
    resolved_cwd: Path,
    ctx: ToolContext,
) -> tuple[list[str] | None, str | None]:
    if not command.strip():
        return None, "command cannot be empty"
    if any(ch in command for ch in ("\n", "\r", "\x00")):
        return None, "control characters and multiline shell scripts are not allowed"

    try:
        if os.name == "nt":
            parts = _split_windows_command(command)
        else:
            shell_tok = _find_unquoted_shell_token(command)
            if shell_tok is not None:
                return None, f"shell composition/redirection token '{shell_tok}' is not allowed"
            parts = shlex.split(command)
    except ValueError as exc:
        return None, f"could not parse command: {exc}"

    if not parts or not parts[0]:
        return None, "empty command"

    executable = Path(parts[0]).stem.lower()
    allowed = (
        {c.lower() for c in ctx.allowed_commands}
        if ctx.allowed_commands is not None
        else set(DEFAULT_ALLOWED_COMMANDS)
    )
    if executable not in allowed:
        return None, f"executable '{executable}' is not in the allowed commands list"

    if executable in {"python", "python3", "py"}:
        if any(p == "-c" or p.startswith("-c") for p in parts[1:]):
            return None, "inline Python (-c) is not allowed"
        parts[0] = sys.executable

    if executable == "node" and any(p in {"-e", "--eval"} for p in parts[1:]):
        return None, "inline Node.js (-e/--eval) is not allowed"

    if executable == "git":
        subcommand = next((p for p in parts[1:] if not p.startswith("-")), "")
        if subcommand not in _READ_ONLY_GIT_SUBCOMMANDS:
            return None, f"git subcommand '{subcommand}' is not allowed (read-only only)"
        if subcommand == "branch" and any(p in {"-d", "-D", "-m", "-M", "-f", "--delete", "--force"} for p in parts[1:]):
            return None, "mutating git branch flags are not allowed"

    if executable == "npm":
        subcommand = next((p for p in parts[1:] if not p.startswith("-")), "")
        if subcommand in {"install", "i", "uninstall", "remove", "publish", "link", "ci"}:
            return None, f"npm subcommand '{subcommand}' is not allowed"

    for part in parts[1:]:
        if part.startswith("-"):
            if "=" in part:
                _, rhs = part.split("=", 1)
                rhs = _strip_outer_quotes(rhs)
                arg_err = _validate_arg_path_and_secret(rhs, resolved_cwd, ctx)
                if arg_err is not None:
                    return None, arg_err
            continue
        if "://" in part:
            continue
        if executable == "git" and ":" in part and not (len(part) >= 2 and part[1] == ":" and part[0].isalpha()):
            _, git_path = part.split(":", 1)
            git_err = _validate_arg_path_and_secret(git_path, resolved_cwd, ctx)
            if git_err is not None:
                return None, git_err
        arg_err = _validate_arg_path_and_secret(part, resolved_cwd, ctx)
        if arg_err is not None:
            return None, arg_err

    return parts, None


def _truncate_stream(text: str, max_chars: int) -> tuple[str, bool]:
    if not text:
        return "", False
    lines = text.splitlines()
    truncated = False
    if len(lines) > _HEAD_LINES + _TAIL_LINES:
        omitted = len(lines) - _HEAD_LINES - _TAIL_LINES
        lines = (
            lines[:_HEAD_LINES]
            + [f"... [{omitted} lines omitted; see log_path] ..."]
            + lines[-_TAIL_LINES:]
        )
        truncated = True
    joined = "\n".join(lines)
    if len(joined) > max_chars:
        half = max(64, (max_chars - 48) // 2)
        joined = (
            joined[:half]
            + "\n... [output truncated by char cap; see log_path] ...\n"
            + joined[-half:]
        )
        truncated = True
    return joined, truncated


def _write_overflow_log(
    command: str,
    stdout_text: str,
    stderr_text: str,
    ctx: ToolContext,
) -> str | None:
    scratch_root = effective_scratch_dir(ctx)
    log_dir = scratch_root / "tool_logs"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    uniq = uuid.uuid4().hex[:8]
    log_file = log_dir / f"run_command_{stamp}_{uniq}.log"
    payload = (
        f"COMMAND: {command}\n"
        f"=== STDOUT ===\n{stdout_text}\n"
        f"=== STDERR ===\n{stderr_text}\n"
    )
    try:
        atomic_write_bytes(log_file, payload.encode("utf-8", errors="replace"))
    except OSError:
        return None
    if log_file.is_relative_to(scratch_root):
        return "@scratch/" + log_file.relative_to(scratch_root).as_posix()
    return str(log_file)


class _WindowsJob:
    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self._handle = _create_job(None, None)
        self._assigned = bool(self._handle and _assign_job(self._handle, int(proc._handle)))

    def terminate(self) -> bool:
        return bool(self._assigned and _terminate_job(self._handle, 1))

    def is_empty(self) -> bool:
        if not self._assigned:
            return False
        accounting = _JobAccounting()
        return bool(
            _query_job(
                self._handle, _JOB_BASIC_ACCOUNTING_INFORMATION,
                ctypes.byref(accounting), ctypes.sizeof(accounting), None,
            )
            and accounting.active_processes == 0
        )

    def close(self) -> None:
        if self._handle:
            _close_handle(self._handle)


def _resume_windows_process(proc: subprocess.Popen[bytes]) -> None:
    # Popen retains the original process handle but closes the primary thread handle.
    status = _nt_resume_process(int(proc._handle))
    if status < 0:
        raise OSError(f"could not resume the suspended command (NTSTATUS 0x{status & 0xFFFFFFFF:08X})")


def _read_windows_pipe(pipe: BinaryIO) -> bytes | None:
    available = wintypes.DWORD()
    fd = pipe.fileno()
    if not _peek_pipe(msvcrt.get_osfhandle(fd), None, 0, None, ctypes.byref(available), None):
        error = ctypes.get_last_error()
        if error in {109, 232, 233}:  # Broken, closing, or disconnected pipe.
            return b""
        raise ctypes.WinError(error)
    if available.value:
        return os.read(fd, min(available.value, 64 * 1024))
    return None


class _WindowsOutput:
    """Collect available bytes without an uncancellable blocking pipe reader."""

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self._proc = proc
        self._stdout = bytearray()
        self._stderr = bytearray()

    def snapshot(self) -> tuple[bytes, bytes]:
        return bytes(self._stdout), bytes(self._stderr)

    def communicate(self, *, timeout: int) -> tuple[bytes, bytes]:
        deadline = monotonic() + timeout
        out_pipe, err_pipe = self._proc.stdout, self._proc.stderr
        assert out_pipe is not None and err_pipe is not None
        try:
            while not (out_pipe.closed and err_pipe.closed):
                progressed = False
                for pipe, output in ((out_pipe, self._stdout), (err_pipe, self._stderr)):
                    if pipe.closed:
                        continue
                    chunk = _read_windows_pipe(pipe)
                    if chunk is None:
                        continue
                    if chunk:
                        output.extend(chunk)
                    else:
                        pipe.close()
                    progressed = True
                remaining = deadline - monotonic()
                if remaining <= 0 and not (out_pipe.closed and err_pipe.closed):
                    raise subprocess.TimeoutExpired(self._proc.args, timeout)
                if not progressed:
                    sleep(min(0.02, remaining))
            self._proc.wait(timeout=max(0.0, deadline - monotonic()))
        except subprocess.TimeoutExpired as exc:
            raise subprocess.TimeoutExpired(self._proc.args, timeout, *self.snapshot()) from exc
        return self.snapshot()


def _terminate_owned_processes(proc: subprocess.Popen[bytes], job: _WindowsJob | None) -> None:
    if job is not None and job.terminate():
        return
    if os.name != "nt" and proc.returncode is None:
        try:
            # The new session's group is pinned by the unreaped launcher PID.
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except OSError:
            pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass


def _owned_processes_exited(proc: subprocess.Popen[bytes], job: _WindowsJob | None) -> bool:
    if proc.poll() is None:
        return False
    if job is not None:
        return job.is_empty()
    if os.name != "nt":
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            pass
    return False


def _decode_stream(raw: bytes | None) -> str:
    return (raw or b"").decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _handle_run_command(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    resolved_cwd, rel_cwd, cwd_err = resolve_workspace_path(
        args.get("cwd", "."),
        ctx,
        check_allowed=False,
        allow_root=True,
    )
    if cwd_err is not None or resolved_cwd is None or rel_cwd is None:
        return cwd_err  # type: ignore[return-value]

    if not resolved_cwd.exists() or not resolved_cwd.is_dir():
        return err_result(
            f"Working directory '{rel_cwd}' does not exist or is not a directory.",
            error_code=ERR_INVALID_TARGET,
            hint="Pass cwd='.' or an existing directory path inside the workspace.",
        )

    command: str = args["command"]
    parts, cmd_err = _validate_command(command, resolved_cwd, ctx)
    if cmd_err or parts is None:
        return err_result(
            f"Command refused: {cmd_err}.",
            error_code=ERR_COMMAND_REFUSED,
            hint="Use an allowlisted non-interactive command without shell operators (e.g., pytest, python script.py).",
        )

    req_timeout: int = args.get("timeout_sec", 0)
    max_ctx_timeout = max(1, ctx.timeout_sec)
    eff_timeout = max_ctx_timeout if req_timeout <= 0 else min(req_timeout, max_ctx_timeout)

    windows = os.name == "nt"
    creationflags = (subprocess.CREATE_NEW_PROCESS_GROUP | _CREATE_SUSPENDED) if windows else 0

    try:
        proc = subprocess.Popen(
            parts,
            shell=False,
            cwd=resolved_cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=build_sanitized_env(),
            creationflags=creationflags,
            start_new_session=not windows,
        )
    except OSError as exc:
        return err_result(
            f"Failed to launch command '{parts[0]}': {exc}.",
            error_code=ERR_INFRA,
            hint="Verify the executable is installed and available on PATH.",
        )

    job = None
    capture = None
    teardown_confirmed: bool | None = None
    try:
        if windows:
            # Place the launcher in its own job before it can create descendants.
            job = _WindowsJob(proc)
            _resume_windows_process(proc)
            capture = _WindowsOutput(proc)
        communicate = capture.communicate if capture is not None else proc.communicate
        try:
            stdout_bytes, stderr_bytes = communicate(timeout=eff_timeout)
        except subprocess.TimeoutExpired as first:
            _terminate_owned_processes(proc, job)
            drained = False
            try:
                stdout_bytes, stderr_bytes = communicate(timeout=_CLEANUP_GRACE_SEC)
                drained = True
            except subprocess.TimeoutExpired as last:
                stdout_bytes, stderr_bytes = last.output, last.stderr
            except OSError:
                stdout_bytes, stderr_bytes = capture.snapshot() if capture is not None else (None, None)
            # The retry reports cumulative output, but can omit one or both streams.
            stdout_bytes = stdout_bytes or first.output
            stderr_bytes = stderr_bytes or first.stderr
            exited = _owned_processes_exited(proc, job)
            teardown_confirmed = drained and exited
    except OSError as exc:
        _terminate_owned_processes(proc, job)
        try:
            proc.wait(timeout=_CLEANUP_GRACE_SEC)
        except (OSError, subprocess.TimeoutExpired):
            pass
        return err_result(
            f"Could not run command '{parts[0]}': {exc}.",
            error_code=ERR_INFRA,
            hint="Check that the command can run and its output can be captured.",
        )
    finally:
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
        if job is not None:
            job.close()

    timed_out = teardown_confirmed is not None
    stdout_raw = _decode_stream(stdout_bytes)
    stderr_raw = _decode_stream(stderr_bytes)

    per_stream_chars = max(256, ctx.max_output_chars // 2)
    out_preview, out_trunc = _truncate_stream(stdout_raw, per_stream_chars)
    err_preview, err_trunc = _truncate_stream(stderr_raw, per_stream_chars)
    was_truncated = out_trunc or err_trunc

    log_path: str | None = None
    if was_truncated or (timed_out and (stdout_raw or stderr_raw)):
        log_path = _write_overflow_log(command, stdout_raw, stderr_raw, ctx)

    data: dict[str, Any] = {
        "command": command,
        "cwd": rel_cwd,
        "exit_code": None if timed_out else proc.returncode,
        "timed_out": timed_out,
        "stdout": out_preview,
        "stderr": err_preview,
        "log_path": log_path,
    }

    if timed_out:
        data["teardown_confirmed"] = teardown_confirmed
        teardown = (
            "Owned process teardown confirmed."
            if teardown_confirmed else "Owned process teardown could not be confirmed."
        )
        hint = (
            f"Command timed out after {eff_timeout}s. {teardown}"
            + (f" Captured partial output saved to '{log_path}'." if log_path else "")
        )
        return err_result(
            f"Command timed out after {eff_timeout}s.",
            error_code=ERR_COMMAND_TIMEOUT,
            data=data,
            hint=hint,
            truncated=was_truncated,
        )

    hint_parts: list[str] = []
    if proc.returncode != 0:
        hint_parts.append(f"Command exited with code {proc.returncode}. Inspect stderr/stdout for failure details.")
    if was_truncated and log_path:
        hint_parts.append(f"Output was truncated. Use read_file(path={log_path!r}) or search_code to inspect full logs.")
    hint = " ".join(hint_parts) if hint_parts else None

    return ok_result(data, truncated=was_truncated, hint=hint)


RUN_COMMAND_SPEC = ToolSpec(
    name="run_command",
    description=(
        "Execute an allowlisted non-interactive verification/build command inside the workspace "
        "with scrubbed env, bounded timeout cleanup, separate stdout/stderr, and external @scratch/ log offloading."
    ),
    effect="exec",
    model_tier="orchestrator_only",
    parameters={
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "Command line to execute (no shell chaining operators)."},
            "cwd": {
                "type": "string",
                "default": ".",
                "description": "Workspace-relative working directory (default '.').",
            },
            "timeout_sec": {
                "type": "integer",
                "minimum": 0,
                "maximum": 600,
                "default": 0,
                "description": "Timeout in seconds (0 uses context default, capped at context timeout).",
            },
        },
        "required": ["command"],
        "additionalProperties": False,
    },
    handler=_handle_run_command,
)
