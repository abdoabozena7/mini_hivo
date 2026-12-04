"""Own the local desktop service from authenticated startup through tree teardown."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import ctypes
from ctypes import wintypes
import http.client
import json
import math
import os
from pathlib import Path
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import time
from typing import Self

from .protocol import HandshakeInfo

_LOOPBACK = "127.0.0.1"
_POLL_SEC = 0.05


def _remove_tree(path: Path) -> None:
    """Remove a private directory, clearing read-only bits and tolerating a transient lock."""
    def clear_and_retry(func, target, *_):
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            pass

    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=clear_and_retry)
        else:
            shutil.rmtree(path, onerror=clear_and_retry)
    except OSError:
        pass
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_CREATE_SUSPENDED = 0x4


class _JobBasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JobIoCounters(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_uint64)
        for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )
    ]


class _JobExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobBasicLimitInformation),
        ("IoInfo", _JobIoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class Win32JobObject:
    """An unnamed, non-inheritable Windows job that kills members on close."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError("Windows Job Objects are not available on this platform")
        kernel32 = self._kernel32 = ctypes.windll.kernel32
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        self._handle = kernel32.CreateJobObjectW(None, None)
        if not self._handle:
            raise ctypes.WinError(kernel32.GetLastError())
        limits = _JobExtendedLimitInformation()
        limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            self._handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits),
        ):
            error = ctypes.WinError(kernel32.GetLastError())
            self.close()
            raise error

    def assign(self, proc: subprocess.Popen[bytes]) -> None:
        if self._handle is None:
            raise RuntimeError("Cannot assign a process to a closed job")
        # Popen retains this native handle even if the child has already exited.
        if not self._kernel32.AssignProcessToJobObject(self._handle, int(proc._handle)):
            raise ctypes.WinError(self._kernel32.GetLastError())

    def close(self) -> None:
        if self._handle is not None:
            if not self._kernel32.CloseHandle(self._handle):
                raise ctypes.WinError(self._kernel32.GetLastError())
            self._handle = None


def _resume_windows_process(proc: subprocess.Popen[bytes]) -> None:
    # Popen closes the primary thread handle, so resume through its process handle.
    resume = ctypes.windll.ntdll.NtResumeProcess
    resume.argtypes = [wintypes.HANDLE]
    resume.restype = ctypes.c_long
    status = resume(int(proc._handle))
    if status < 0:
        raise OSError(f"Could not resume launched process (NTSTATUS 0x{status & 0xffffffff:08x})")


def spawn_managed_process(
    argv: Sequence[str | os.PathLike[str]],
    *,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    stdout: int | None = None,
) -> tuple[subprocess.Popen[bytes], Win32JobObject | _WindowsFallbackTree | None]:
    """Spawn an isolated process group and, on Windows, attach it to a new job."""
    job = None
    if os.name == "nt":
        try:
            job = Win32JobObject()
        except OSError:
            pass
    proc = None
    try:
        windows = os.name == "nt"
        # In particular, a Windows venv launcher can spawn Python immediately.
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | _CREATE_SUSPENDED if windows else 0
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=stdout,
            creationflags=flags, start_new_session=not windows,
        )
        if job is not None:
            try:
                job.assign(proc)
            except OSError:
                # Older Windows hosts can deny nested jobs. Still own the process by PID.
                job.close()
                job = None
        if windows:
            _resume_windows_process(proc)
        if windows and job is None:
            return proc, _WindowsFallbackTree(proc)
        return proc, job
    except BaseException:
        if job is not None:
            job.close()
        if proc is not None:
            terminate_process_tree(proc)
        raise


class _ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
    ]


def _windows_parent_pids() -> dict[int, int]:
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    first, next_entry = kernel32.Process32FirstW, kernel32.Process32NextW
    for read_entry in (first, next_entry):
        read_entry.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)]
        read_entry.restype = wintypes.BOOL
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(kernel32.GetLastError())
    try:
        parents = {}
        entry = _ProcessEntry(dwSize=ctypes.sizeof(_ProcessEntry))
        more = first(snapshot, ctypes.byref(entry))
        while more:
            parents[entry.th32ProcessID] = entry.th32ParentProcessID
            more = next_entry(snapshot, ctypes.byref(entry))
        return parents
    finally:
        kernel32.CloseHandle(snapshot)


def _windows_process_birth(handle: int) -> int:
    kernel32 = ctypes.windll.kernel32
    process_times = kernel32.GetProcessTimes
    process_times.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
    process_times.restype = wintypes.BOOL
    created = wintypes.FILETIME()
    ignored = wintypes.FILETIME()
    if not process_times(handle, ctypes.byref(created), *([ctypes.byref(ignored)] * 3)):
        raise ctypes.WinError(kernel32.GetLastError())
    return (created.dwHighDateTime << 32) | created.dwLowDateTime


class _WindowsFallbackTree:
    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        kernel32 = self._kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateProcess.restype = wintypes.BOOL
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        self._proc = proc
        self._births = {proc.pid: _windows_process_birth(int(proc._handle))}
        self._handles: dict[int, int] = {}

    def remember(self) -> bool:
        kernel32 = self._kernel32
        access = 0x00100000 | 0x1000 | 0x1  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE
        parents = _windows_parent_pids()
        found = False
        while True:
            added = False
            for pid, parent in parents.items():
                if parent not in self._births or pid in self._births:
                    continue
                handle = kernel32.OpenProcess(access, False, pid)
                if not handle:
                    error = ctypes.WinError(kernel32.GetLastError())
                    if _windows_parent_pids().get(pid) == parent:
                        raise error
                    continue
                try:
                    # Confirm the relationship after pinning the PID and rule out earlier PID generations.
                    birth = _windows_process_birth(handle)
                    if birth >= self._births[parent] and _windows_parent_pids().get(pid) == parent:
                        self._births[pid] = birth
                        self._handles[pid] = handle
                        handle = None
                        added = found = True
                finally:
                    if handle is not None:
                        kernel32.CloseHandle(handle)
            if not added:
                return found

    def stop(self, timeout: float) -> None:
        kernel32 = self._kernel32
        deadline = time.monotonic() + timeout
        try:
            # The venv redirector can take the real interpreter with it. Pin both before killing it.
            self.remember()
            self._proc.kill()
            self._proc.wait(timeout=timeout)
            while True:
                for handle in reversed(self._handles.values()):
                    if kernel32.WaitForSingleObject(handle, 0) == 0:
                        continue
                    if not kernel32.TerminateProcess(handle, 1):
                        error = ctypes.WinError(kernel32.GetLastError())
                        if kernel32.WaitForSingleObject(handle, 0) != 0:
                            raise error
                    remaining_ms = max(0, min(0xfffffffe, int((deadline - time.monotonic()) * 1000)))
                    if kernel32.WaitForSingleObject(handle, remaining_ms) != 0:
                        raise subprocess.TimeoutExpired(self._proc.args, timeout)
                if not self.remember():
                    break
        finally:
            for handle in self._handles.values():
                kernel32.CloseHandle(handle)
            self._handles.clear()
            self._births = {self._proc.pid: self._births[self._proc.pid]}
            if self._proc.poll() is None:
                self._proc.kill()
                self._proc.wait(timeout=timeout)


def poll_managed_process(
    proc: subprocess.Popen[bytes], job: Win32JobObject | _WindowsFallbackTree | None,
) -> int | None:
    if isinstance(job, _WindowsFallbackTree):
        job.remember()
    return proc.poll()


def terminate_process_tree(
    proc: subprocess.Popen[bytes],
    timeout_sec: float = 5.0,
    *,
    job: Win32JobObject | _WindowsFallbackTree | None = None,
) -> None:
    """Stop a managed group and reap its root, without matching executable names."""
    if not math.isfinite(timeout_sec) or timeout_sec < 0:
        raise ValueError("timeout_sec must be finite and non-negative")
    if isinstance(job, Win32JobObject):
        job.close()
    elif os.name == "nt":
        tree = job if job is not None else _WindowsFallbackTree(proc)
        tree.stop(max(1.0, timeout_sec))
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            if proc.poll() is None:
                proc.terminate()
        try:
            proc.wait(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            pass
        try:
            # Descendants may outlive the group leader or ignore SIGTERM.
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            if proc.poll() is None:
                proc.kill()
    proc.wait(timeout=max(1.0, timeout_sec))


def _healthy(handshake: HandshakeInfo, timeout_sec: float) -> bool:
    connection = http.client.HTTPConnection(_LOOPBACK, handshake.port, timeout=timeout_sec)
    try:
        connection.request("GET", "/api/health", headers={
            "x-hivo-auth-token": handshake.auth_token, "Connection": "close",
        })
        with connection.getresponse() as response:
            if response.status != 200:
                return False
            response.read(8192)
            return True
    except (OSError, http.client.HTTPException):
        return False
    except ValueError:
        raise ValueError("Service handshake contains an invalid HTTP auth token") from None
    finally:
        connection.close()


class ManagedServiceProcess:
    """Start the loopback HTTP service and publish its connection only once healthy.

    An explicit handshake path must not already exist. By default a private
    per-launch directory under app_data_dir holds the handshake until stop().
    """

    def __init__(
        self,
        *,
        app_data_dir: str | os.PathLike[str],
        python_exe: str | os.PathLike[str] = sys.executable,
        port: int = 0,
        handshake_path: str | os.PathLike[str] | None = None,
        startup_timeout_sec: float = 10.0,
        cwd: str | os.PathLike[str] | None = None,
    ) -> None:
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("port must be between 0 and 65535")
        if not math.isfinite(startup_timeout_sec) or startup_timeout_sec <= 0:
            raise ValueError("startup_timeout_sec must be finite and positive")
        self.app_data_dir = Path(app_data_dir).expanduser().resolve()
        self.python_exe = python_exe
        self.port = port
        self.startup_timeout_sec = startup_timeout_sec
        self.cwd = cwd
        self._explicit_path = Path(handshake_path).expanduser().absolute() if handshake_path else None
        self.handshake_path = self._explicit_path
        self.handshake: HandshakeInfo | None = None
        self._handshake_dir: Path | None = None
        self._owns_handshake = False
        self._proc: subprocess.Popen[bytes] | None = None
        self._job: Win32JobObject | _WindowsFallbackTree | None = None

    @property
    def base_url(self) -> str | None:
        return f"http://{_LOOPBACK}:{self.handshake.port}" if self.handshake is not None else None

    def is_alive(self) -> bool:
        return self._proc is not None and poll_managed_process(self._proc, self._job) is None

    def start(self, *, cancelled: Callable[[], bool] | None = None) -> Self:
        if self._proc is not None:
            raise RuntimeError("Stop the current service before starting another")
        deadline = time.monotonic() + self.startup_timeout_sec
        try:
            if cancelled is not None and cancelled():
                raise InterruptedError("Service startup interrupted")
            self.app_data_dir.mkdir(parents=True, exist_ok=True)
            if self._explicit_path is None:
                directory = self.app_data_dir / f".studio-session-{secrets.token_hex(16)}"
                directory.mkdir(mode=0o700)
                self._handshake_dir = directory
                self.handshake_path = directory / "handshake.json"
            else:
                self.handshake_path = self._explicit_path
                self.handshake_path.parent.mkdir(parents=True, exist_ok=True)
                if os.path.lexists(self.handshake_path):
                    raise FileExistsError("Service handshake path already exists")
            self._owns_handshake = True
            self._proc, self._job = spawn_managed_process(
                [self.python_exe, "-m", "hivo.desktop.http_server", "--host", _LOOPBACK,
                 "--port", str(self.port), "--handshake-file", str(self.handshake_path),
                 "--app-data-dir", str(self.app_data_dir)],
                cwd=self.cwd, stdout=subprocess.DEVNULL,
            )
            self.handshake = self._wait_ready(deadline, cancelled)
            return self
        except BaseException:
            self.stop()
            raise

    def _wait_ready(self, deadline: float, cancelled: Callable[[], bool] | None) -> HandshakeInfo:
        assert self._proc is not None and self.handshake_path is not None
        handshake = None
        while time.monotonic() < deadline:
            if cancelled is not None and cancelled():
                raise InterruptedError("Service startup interrupted")
            if (code := poll_managed_process(self._proc, self._job)) is not None:
                raise RuntimeError(f"Desktop service exited before readiness (exit code {code})")
            if handshake is None:
                try:
                    payload = json.loads(self.handshake_path.read_text(encoding="utf-8"))
                except (FileNotFoundError, PermissionError, UnicodeDecodeError, json.JSONDecodeError):
                    pass
                else:
                    # A Windows venv can report the interpreter PID, not its redirector PID.
                    handshake = HandshakeInfo.from_dict(payload)
                    if self.port != 0 and handshake.port != self.port:
                        raise ValueError("Service handshake port does not match the requested port")
            remaining = deadline - time.monotonic()
            if handshake is not None and remaining > 0 and _healthy(handshake, min(0.25, remaining)):
                if time.monotonic() < deadline and self.is_alive():
                    return handshake
            time.sleep(max(0.0, min(_POLL_SEC, deadline - time.monotonic())))
        waiting_for = "the handshake" if handshake is None else "authenticated health"
        raise TimeoutError(f"Timed out after {self.startup_timeout_sec:g}s waiting for {waiting_for}")

    def stop(self, timeout_sec: float = 5.0) -> None:
        if self._proc is not None:
            terminate_process_tree(self._proc, timeout_sec, job=self._job)
            self._proc = self._job = None
        self.handshake = None
        if self._handshake_dir is not None:
            _remove_tree(self._handshake_dir)
            self._handshake_dir = None
        elif self._owns_handshake and self.handshake_path is not None:
            try:
                self.handshake_path.unlink(missing_ok=True)
            except PermissionError:
                pass
        self._owns_handshake = False
