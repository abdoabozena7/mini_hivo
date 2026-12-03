"""Isolated Docker execution for verification commands.

Commands run against a disposable staged copy of the workspace, with no network, bounded
resources and a scrubbed host environment, so the real workspace is never mutated. A missing
or unreachable Docker is reported as ``verification_unavailable`` and never as a pass.
"""

from __future__ import annotations

import fnmatch
import os
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from hivo.desktop.protocol import VerificationCheckRecord

DEFAULT_IMAGE = "python:3.12-slim"
CONTAINER_WORKDIR = "/workspace"
_OUTPUT_DETAIL_LIMIT = 4000

_SKIPPED_DIR_NAMES = frozenset({".git", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache"})
_ENV_TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist")
_SECRET_FILE_PATTERNS = (
    "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    ".npmrc", ".pypirc", ".netrc", ".git-credentials", "*.kdbx", "*.tfstate",
)
_ENV_PASSTHROUGH = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "HOME", "USERPROFILE",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "TEMP", "TMP",
    "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY",
)
_UNAVAILABLE_MARKERS = (
    "cannot connect to the docker daemon",
    "is the docker daemon running",
    "error during connect",
    "unable to find image",
    "pull access denied",
    "no such image",
    "manifest unknown",
    "repository does not exist",
)

Runner = Callable[..., "subprocess.CompletedProcess[bytes]"]


class DockerUnavailableError(RuntimeError):
    """Raised when Docker cannot run the command and unavailability is not allowed."""


@dataclass(frozen=True)
class DockerHealthStatus:
    available: bool
    server_version: str | None
    detail: str


@dataclass(frozen=True)
class ContainerExecResult:
    available: bool
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    unavailable_reason: str | None = None
    container_name: str | None = None
    image: str | None = None
    staged_path: str | None = None

    def to_verification_check(
        self, *, check_id: str, name: str, kind: str = "docker_sandbox",
    ) -> VerificationCheckRecord:
        details: dict[str, object] = {
            "available": self.available,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "image": self.image,
            "stdout": _clip(self.stdout),
            "stderr": _clip(self.stderr),
        }
        if not self.available:
            reason = self.unavailable_reason or "Docker is unavailable."
            details["unavailable_reason"] = reason
            return VerificationCheckRecord(
                check_id, kind, name, "verification_unavailable",
                f"Isolated Docker verification unavailable: {reason}", details, (),
            )
        if self.timed_out:
            status, summary = "verified_failed", "Container command timed out and was killed."
        elif self.exit_code == 0:
            status, summary = "verified_passed", "Container command exited 0."
        else:
            status, summary = "verified_failed", f"Container command exited {self.exit_code}."
        return VerificationCheckRecord(check_id, kind, name, status, summary, details, ())


def _clip(text: str) -> str:
    if len(text) <= _OUTPUT_DETAIL_LIMIT:
        return text
    return text[:_OUTPUT_DETAIL_LIMIT] + "...[truncated]"


def _scrubbed_env() -> dict[str, str]:
    upper = {key.upper(): value for key, value in os.environ.items()}
    return {key: upper[key] for key in _ENV_PASSTHROUGH if key in upper}


def _decode(data: object) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return str(data)


def probe_docker_status(timeout_sec: float = 4.0, runner: Runner = subprocess.run) -> DockerHealthStatus:
    """Ask the Docker daemon for its version without ever blocking on stdin or the network."""
    try:
        completed = runner(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout_sec,
            shell=False, check=False, env=_scrubbed_env(),
        )
    except FileNotFoundError:
        return DockerHealthStatus(False, None, "Docker CLI not found on PATH.")
    except subprocess.TimeoutExpired:
        return DockerHealthStatus(False, None, f"Docker did not respond within {timeout_sec:g}s.")
    except OSError as exc:
        return DockerHealthStatus(False, None, f"Docker CLI could not be started: {exc}")
    stdout, stderr = _decode(completed.stdout).strip(), _decode(completed.stderr).strip()
    if completed.returncode != 0 or not stdout:
        detail = stderr or stdout or f"docker info exited {completed.returncode}."
        return DockerHealthStatus(False, None, detail.splitlines()[0])
    return DockerHealthStatus(True, stdout.splitlines()[0].strip(), "Docker daemon is reachable.")


def _is_secret_file(name: str) -> bool:
    lowered = name.lower()
    if lowered == ".env" or lowered.startswith(".env."):
        return not lowered.endswith(_ENV_TEMPLATE_SUFFIXES)
    return any(fnmatch.fnmatch(lowered, pattern) for pattern in _SECRET_FILE_PATTERNS)


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _is_reparse_point(path: Path) -> bool:
    """True for symlinks, NTFS junctions and any other reparse point."""
    try:
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            return True
        return bool(getattr(os.lstat(path), "st_reparse_tag", 0))
    except OSError:
        return True


def stage_workspace_copy(workspace_root: Path, staging_root: Path) -> Path:
    """Copy the live workspace (dirty and untracked files included) into a fresh directory.

    Host secrets (``.env`` files, private keys), ``.git``, virtualenvs and caches are skipped,
    and symlinks, junctions and other reparse points are never followed or copied so the copy
    cannot reach outside the workspace.
    """
    source = Path(workspace_root).resolve()
    if not source.is_dir():
        raise NotADirectoryError(f"Workspace is not a directory: {source}")
    base = Path(staging_root).resolve()
    if base == source or _is_within(source, base):
        raise ValueError("staging_root must not be the workspace or one of its parents.")
    base.mkdir(parents=True, exist_ok=True)
    destination = Path(tempfile.mkdtemp(prefix="hivo-sandbox-", dir=base)) / "workspace"
    destination.mkdir()

    for current, dirnames, filenames in os.walk(source, followlinks=False):
        current_path = Path(current)
        dirnames[:] = [
            name for name in dirnames
            if name not in _SKIPPED_DIR_NAMES
            and not _is_reparse_point(current_path / name)
            and not _is_within((current_path / name).resolve(), base)
        ]
        target_dir = destination / current_path.relative_to(source)
        target_dir.mkdir(parents=True, exist_ok=True)
        for filename in filenames:
            file_path = current_path / filename
            if _is_reparse_point(file_path) or _is_secret_file(filename):
                continue
            shutil.copy2(file_path, target_dir / filename)
    return destination


def _discard(path: Path) -> None:
    shutil.rmtree(path.parent, ignore_errors=True)


class IsolatedDockerSandbox:
    def __init__(
        self,
        *,
        runner: Runner = subprocess.run,
        staging_root: Path | None = None,
        allow_unavailable: bool = True,
        probe_timeout_sec: float = 4.0,
        keep_staging: bool = False,
    ) -> None:
        self._runner = runner
        self._staging_root = Path(staging_root) if staging_root is not None else None
        self._allow_unavailable = allow_unavailable
        self._probe_timeout_sec = probe_timeout_sec
        self._keep_staging = keep_staging

    def probe_docker_status(self, timeout_sec: float | None = None) -> DockerHealthStatus:
        return probe_docker_status(
            self._probe_timeout_sec if timeout_sec is None else timeout_sec, self._runner,
        )

    def build_run_command(
        self, container_name: str, staged_path: Path, command: Sequence[str], image: str,
    ) -> list[str]:
        return [
            "docker", "run", "--rm", "-i",
            "--name", container_name,
            "--network", "none",
            "--cpus", "1",
            "--memory", "512m",
            "--pids-limit", "64",
            "--security-opt", "no-new-privileges",
            "-v", f"{staged_path}:{CONTAINER_WORKDIR}:rw",
            "-w", CONTAINER_WORKDIR,
            image, *command,
        ]

    def run_in_container(
        self,
        workspace_root: Path,
        command: list[str],
        *,
        image: str = DEFAULT_IMAGE,
        timeout_sec: float = 30.0,
        stdin_bytes: bytes | None = None,
        allow_unavailable: bool | None = None,
    ) -> ContainerExecResult:
        if not command or not all(isinstance(part, str) for part in command):
            raise ValueError("command must be a non-empty list of strings.")
        tolerate = self._allow_unavailable if allow_unavailable is None else allow_unavailable

        health = self.probe_docker_status()
        if not health.available:
            return self._unavailable(health.detail, tolerate, image)

        staging_base = self._staging_root
        owns_base = staging_base is None
        if staging_base is None:
            staging_base = Path(tempfile.mkdtemp(prefix="hivo-staging-"))
        try:
            staged = stage_workspace_copy(workspace_root, staging_base)
            try:
                return self._execute(staged, list(command), image, timeout_sec, stdin_bytes, tolerate)
            finally:
                if not self._keep_staging:
                    _discard(staged)
        finally:
            if owns_base and not self._keep_staging:
                shutil.rmtree(staging_base, ignore_errors=True)

    def _unavailable(self, reason: str, tolerate: bool, image: str | None) -> ContainerExecResult:
        if not tolerate:
            raise DockerUnavailableError(reason)
        return ContainerExecResult(
            available=False, exit_code=None, stdout="", stderr="", timed_out=False,
            unavailable_reason=reason, image=image,
        )

    def _execute(
        self, staged: Path, command: list[str], image: str, timeout_sec: float,
        stdin_bytes: bytes | None, tolerate: bool,
    ) -> ContainerExecResult:
        container_name = f"hivo-sandbox-{uuid.uuid4().hex[:16]}"
        argv = self.build_run_command(container_name, staged, command, image)
        kwargs: dict[str, object] = {
            "capture_output": True, "timeout": timeout_sec, "shell": False, "check": False,
            "env": _scrubbed_env(),
        }
        if stdin_bytes is None:
            kwargs["stdin"] = subprocess.DEVNULL
        else:
            kwargs["input"] = stdin_bytes
        kept = str(staged) if self._keep_staging else None

        try:
            completed = self._runner(argv, **kwargs)
        except subprocess.TimeoutExpired as exc:
            self._kill_container(container_name)
            return ContainerExecResult(
                available=True, exit_code=None, stdout=_decode(exc.stdout),
                stderr=_decode(exc.stderr), timed_out=True, container_name=container_name,
                image=image, staged_path=kept,
            )
        except OSError as exc:
            return self._unavailable(f"Docker CLI could not be started: {exc}", tolerate, image)

        stdout, stderr = _decode(completed.stdout), _decode(completed.stderr)
        lowered = stderr.lower()
        if completed.returncode == 125 and any(marker in lowered for marker in _UNAVAILABLE_MARKERS):
            reason = stderr.strip().splitlines()[0] if stderr.strip() else "Docker could not run the image."
            return self._unavailable(reason, tolerate, image)
        return ContainerExecResult(
            available=True, exit_code=completed.returncode, stdout=stdout, stderr=stderr,
            timed_out=False, container_name=container_name, image=image, staged_path=kept,
        )

    def _kill_container(self, container_name: str) -> None:
        for argv in (["docker", "kill", container_name], ["docker", "rm", "-f", container_name]):
            try:
                self._runner(
                    argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=10.0,
                    shell=False, check=False, env=_scrubbed_env(),
                )
            except (OSError, subprocess.SubprocessError):
                pass
