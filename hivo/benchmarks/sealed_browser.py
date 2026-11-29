"""Evaluator-only Docker boundary for grading static browser artifacts.

The evaluator, never the candidate, selects the trusted local Linux image,
the baked-in Node oracle, and its expected check IDs. Only explicitly selected
HTML/CSS/JS bytes cross from the candidate into the container.
"""

from __future__ import annotations

import base64
from collections.abc import Collection, Mapping
import json
import os
import re
import subprocess
import threading
import time
import uuid


_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
_REPOSITORY = re.compile(
    r"(?:[a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?/)?"
    r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+|/[a-z0-9]+)*"
)
_CONTAINER_ID = re.compile(rb"[0-9a-f]{64}")
_OWNER_LABEL = "com.mini-hivo.sealed-browser"
_ORACLE_DIR = "/opt/hivo-browser/oracles/"
_ORACLE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}\.(?:cjs|mjs|js)")
_ARTIFACT_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
_CHECK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
_CHECK_STATES = frozenset({"passed", "failed", "error"})
_ORACLE_ERRORS = frozenset({"invalid_input", "browser_unavailable", "browser_error"})
_SUFFIXES = frozenset({".html", ".css", ".js"})
_MAX_FILES = 32
_MAX_FILE_BYTES = 512 * 1024
_MAX_ARTIFACT_BYTES = 2 * 1024 * 1024
_MAX_STDOUT = 16 * 1024
_CLEANUP_SECONDS = 5

_DOCKER_INFO = (
    "{{.OSType}} {{.MemoryLimit}} {{.SwapLimit}} {{.PidsLimit}} {{.CPUCfsQuota}} "
    "{{range .SecurityOptions}}{{.}} {{end}}"
)
_IMAGE_INFO = '{{.Os}} {{.Id}} {{json (index .Config "Volumes")}}'
_EXIT_INFO = "{{.Id}} {{.State.Status}} {{.State.Pid}} {{.State.ExitCode}}"
_HOST_ENV = frozenset({
    "APPDATA", "HOME", "LOCALAPPDATA", "PATH", "PATHEXT", "SYSTEMDRIVE",
    "SYSTEMROOT", "USERPROFILE", "WINDIR",
})
_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "FTP_PROXY", "ALL_PROXY")
_PROFILE = (
    "--pull=never", "--runtime=runc", "--network=none", "--read-only",
    "--user=65534:65534", "--cap-drop=ALL", "--security-opt=no-new-privileges",
    "--ipc=private", "--cgroupns=private", "--restart=no", "--no-healthcheck",
    "--memory=768m", "--memory-swap=768m", "--cpus=1", "--pids-limit=256",
    "--shm-size=64m", "--ulimit=core=0", "--ulimit=nofile=1024:1024",
    "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=96m,nr_inodes=8192,mode=1777",
    "--log-driver=none", "--workdir=/tmp", "--env=HOME=/tmp", "--env=TMPDIR=/tmp",
    "--env=XDG_CACHE_HOME=/tmp/cache", "--env=XDG_CONFIG_HOME=/tmp/config",
    # Suppress automatic proxy injection from the Docker client's config.
    *(f"--env={name}=" for proxy in _PROXY_VARS for name in (proxy, proxy.lower())),
    "--entrypoint=node", "--interactive",
)


class _BoundaryError(Exception):
    pass


def _quarantine(error: str) -> dict:
    return {"status": "quarantined", "passed": False, "checks": {}, "error": error}


def _valid_image(image: str) -> bool:
    if type(image) is not str or len(image) > 327:
        return False
    repository, sep, digest = image.partition("@")
    if not sep:
        return _IMAGE_ID.fullmatch(repository) is not None
    return _REPOSITORY.fullmatch(repository) is not None and _IMAGE_ID.fullmatch(digest) is not None


def _artifact_payload(artifacts: Mapping[str, bytes]) -> bytes:
    if not isinstance(artifacts, Mapping) or not 1 <= len(artifacts) <= _MAX_FILES:
        raise _BoundaryError("invalid_input")
    selected: dict[str, str] = {}
    seen: set[str] = set()
    directories: set[str] = set()
    total = 0
    for path, content in artifacts.items():
        if len(selected) == _MAX_FILES or type(path) is not str or len(path) > 192 or type(content) is not bytes:
            raise _BoundaryError("invalid_input")
        parts = path.split("/")
        _, dot, extension = parts[-1].rpartition(".")
        if (
            len(parts) > 6
            or any(not _ARTIFACT_SEGMENT.fullmatch(part) or part.endswith(".") for part in parts)
            or dot + extension.lower() not in _SUFFIXES
        ):
            raise _BoundaryError("invalid_input")
        key = path.lower()
        parents = {"/".join(parts[:index]).lower() for index in range(1, len(parts))}
        if key in seen or key in directories or parents & seen:
            raise _BoundaryError("invalid_input")
        seen.add(key)
        directories.update(parents)
        total += len(content)
        if len(content) > _MAX_FILE_BYTES or total > _MAX_ARTIFACT_BYTES:
            raise _BoundaryError("invalid_input")
        selected[path] = base64.b64encode(content).decode("ascii")
    return json.dumps({"artifacts": selected}, separators=(",", ":"), sort_keys=True).encode("ascii")


def _expected_checks(required_checks: Collection[str]) -> frozenset[str]:
    if (
        isinstance(required_checks, (str, bytes))
        or not isinstance(required_checks, Collection)
        or not 1 <= len(required_checks) <= 32
        or any(type(check) is not str or not _CHECK_ID.fullmatch(check) for check in required_checks)
    ):
        raise _BoundaryError("invalid_input")
    expected = frozenset(required_checks)
    if len(expected) != len(required_checks):
        raise _BoundaryError("invalid_input")
    return expected


def _time_left(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _BoundaryError("timeout")
    return remaining


def _docker(
    args: tuple[str, ...], deadline: float, *, data: bytes | None = None,
) -> tuple[int, bytes]:
    _time_left(deadline)
    endpoint = (
        "npipe:////./pipe/dockerDesktopLinuxEngine" if os.name == "nt" else "unix:///var/run/docker.sock"
    )
    env = {key: value for key, value in os.environ.items() if key.upper() in _HOST_ENV}
    try:
        proc = subprocess.Popen(
            ["docker", "--host", endpoint, *args], env=env, shell=False,
            stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, close_fds=True,
        )
    except OSError:
        raise _BoundaryError("docker_unavailable") from None

    output = bytearray()
    io_failed = threading.Event()

    def read_output() -> None:
        try:
            with proc.stdout as pipe:
                output.extend(pipe.read(_MAX_STDOUT + 1))
            if len(output) > _MAX_STDOUT:
                proc.kill()
        except OSError:
            io_failed.set()

    def write_input() -> None:
        try:
            with proc.stdin as pipe:
                pipe.write(data)
        except OSError:
            io_failed.set()

    workers = [threading.Thread(target=read_output, daemon=True)]
    if data is not None:
        workers.append(threading.Thread(target=write_input, daemon=True))
    try:
        for worker in workers:
            worker.start()
        returncode = proc.wait(timeout=_time_left(deadline))
        for worker in workers:
            worker.join(timeout=_time_left(deadline))
        if any(worker.is_alive() for worker in workers):
            raise _BoundaryError("timeout")
        if len(output) > _MAX_STDOUT:
            raise _BoundaryError("stdout_limit")
        if io_failed.is_set():
            raise _BoundaryError("docker_io_error")
        return returncode, bytes(output)
    except subprocess.TimeoutExpired:
        raise _BoundaryError("timeout") from None
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                pass
        for worker in workers:
            if worker.is_alive():
                worker.join(timeout=0.1)


def _local_image(image: str, deadline: float) -> str:
    code, raw = _docker(("info", "--format", _DOCKER_INFO), deadline)
    if code:
        raise _BoundaryError("docker_unavailable")
    info = raw.split()
    if info[:5] != [b"linux", b"true", b"true", b"true", b"true"] or (
        b"name=seccomp,profile=builtin" not in info[5:]
    ):
        raise _BoundaryError("docker_isolation_unavailable")
    code, raw = _docker(("image", "inspect", "--format", _IMAGE_INFO, image), deadline)
    if code:
        raise _BoundaryError("image_unavailable")
    fields = raw.decode("ascii", errors="replace").strip().split(" ", 2)
    if (
        len(fields) != 3 or fields[0] != "linux" or not _IMAGE_ID.fullmatch(fields[1])
        or (_IMAGE_ID.fullmatch(image) and fields[1] != image)
        or fields[2] not in ("null", "{}")
    ):
        raise _BoundaryError("invalid_image_profile")
    return fields[1]


def _remove_ours(container: bytes | None, name: str, owner: str, *, create_replied: bool) -> bool:
    deadline = time.monotonic() + _CLEANUP_SECONDS
    try:
        if container is None:
            # A stopped container can exist even if create's reply was lost.
            code, raw = _docker((
                "container", "ls", "--all", "--quiet", "--no-trunc",
                "--filter", f"label={_OWNER_LABEL}={owner}", "--filter", f"name=^/{name}$",
            ), deadline)
            if code:
                return False
            container = raw.strip()
            if not container:
                # With no reply, an empty listing need not fence an in-flight create.
                return create_replied
        if not _CONTAINER_ID.fullmatch(container):
            return False
        code, raw = _docker(("container", "rm", "--force", "--volumes", container.decode("ascii")), deadline)
        return code == 0 and raw.strip() == container
    except _BoundaryError:
        return False


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _verdict(raw: bytes, expected: frozenset[str]) -> dict:
    if len(raw) > _MAX_STDOUT or not raw.endswith(b"\n") or b"\n" in raw[:-1]:
        return _quarantine("invalid_stdout")
    try:
        result = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (ValueError, RecursionError):
        return _quarantine("invalid_stdout")
    if type(result) is not dict or result.keys() != {"passed", "checks", "error"}:
        return _quarantine("invalid_stdout")
    passed, checks, error = result["passed"], result["checks"], result["error"]
    if type(passed) is not bool or type(checks) is not dict:
        return _quarantine("invalid_stdout")
    if error is not None:
        if type(error) is str and error in _ORACLE_ERRORS and not passed:
            return _quarantine(error)
        return _quarantine("invalid_stdout")
    if expected - checks.keys():
        return _quarantine("missing_checks")
    if checks.keys() != expected or any(
        type(state) is not str or state not in _CHECK_STATES for state in checks.values()
    ):
        return _quarantine("invalid_stdout")
    if passed is not all(state == "passed" for state in checks.values()):
        return _quarantine("invalid_stdout")
    if "error" in checks.values():
        return _quarantine("check_error")
    return {"status": "passed" if passed else "failed", "passed": passed, "checks": checks, "error": None}


def run_sealed_browser(
    image: str, artifacts: Mapping[str, bytes], oracle: str, *,
    required_checks: Collection[str], timeout_sec: float = 45,
) -> dict:
    """Run a trusted Node oracle baked under ``/opt/hivo-browser/oracles/``.

    ``image`` is a full local image ID or repository@sha256 digest; no image
    is fetched. ``oracle`` is the trusted script's basename (or its exact path
    under that directory). The image must provide Node and readable browser
    dependencies for UID/GID 65534, without declared volumes or secrets.
    Docker Desktop's Linux engine (Windows) or the local system socket (Linux)
    is used, not an environment-selected Docker context.

    Stdin is one UTF-8 JSON object, ``{"artifacts": {"relative.js": "<base64>"}}``,
    consumed to EOF. Artifact names are slash-separated relative paths, with
    at most 32 files, 512 KiB per file and 2 MiB total. The oracle must restrict
    browser loads to these exact bytes. On exit 0 stdout must be one
    newline-terminated JSON object with
    ``passed`` (bool), ``checks`` (every expected ID mapped to ``passed``,
    ``failed`` or ``error``), and ``error`` (null or a fixed oracle error).
    Only complete, internally consistent verdicts can pass. Quarantines return
    no check evidence or raw output. The 120-second maximum execution timeout
    excludes the separate bounded cleanup attempt.
    """
    if not _valid_image(image):
        return _quarantine("invalid_image")
    if (
        type(oracle) is not str or len(oracle) > len(_ORACLE_DIR) + 67
        or type(timeout_sec) not in (int, float) or not 0 < timeout_sec <= 120
    ):
        return _quarantine("invalid_input")
    basename = oracle.removeprefix(_ORACLE_DIR)
    if not _ORACLE_NAME.fullmatch(basename):
        return _quarantine("invalid_input")
    try:
        expected = _expected_checks(required_checks)
        data = _artifact_payload(artifacts)
        deadline = time.monotonic() + timeout_sec
        image_id = _local_image(image, deadline)
    except _BoundaryError as exc:
        return _quarantine(str(exc))

    owner = uuid.uuid4().hex
    name = f"hivo-sealed-browser-{owner}"
    container = None
    create_replied = False
    try:
        code, raw = _docker((
            "container", "create", "--name", name, "--label", f"{_OWNER_LABEL}={owner}",
            *_PROFILE, image_id, _ORACLE_DIR + basename,
        ), deadline)
        create_replied = True
        if code or not _CONTAINER_ID.fullmatch(raw.strip()):
            raise _BoundaryError("container_create_failed")
        container = raw.strip()
        identity = container.decode("ascii")
        code, raw = _docker(("container", "start", "--attach", "--interactive", identity), deadline, data=data)
        if code:
            raise _BoundaryError("grader_exit_error")
        code, state = _docker(("container", "inspect", "--format", _EXIT_INFO, identity), deadline)
        if code or state.split() != [container, b"exited", b"0", b"0"]:
            raise _BoundaryError("grader_exit_unconfirmed")
        result = _verdict(raw, expected)
    except _BoundaryError as exc:
        result = _quarantine(str(exc))
    finally:
        removed = _remove_ours(container, name, owner, create_replied=create_replied)
    return result if removed else _quarantine("cleanup_failed")
