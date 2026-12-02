"""Layer 3 sandboxed runtime, import-purity, CLI zero-arg, and adversarial probe verifier."""

from __future__ import annotations

import ast
import base64
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Literal, Protocol, runtime_checkable

from .swarm_types import ArtifactCertificate, LayerVerdict


DEFAULT_SANDBOX_IMAGE = "sha256:d66e41ab79751eb5471a3adea9abb577cae45612ab0377c73a07a44ed580157a"
MAX_SANDBOX_OUTPUT_CHARS = 2000
MAX_FAILURE_SUMMARY_CHARS = 500
MAX_PATH_SEGMENTS = 4  # Up to 3 nested subdirectories + filename (e.g., a/b/c/mod.py)

_IMPORT_ERROR_MARKER = "__HIVO_IMPORT_ERROR__"
_MISSING_PY_EXPORTS_MARKER = "__HIVO_MISSING_EXPORTS__:"
_MISSING_JS_EXPORTS_MARKER = "__HIVO_MISSING_JS__:"
_BROKEN_JS_BUILTIN_MARKER = "__HIVO_BROKEN_JS_BUILTIN__:"
_UNHANDLED_CLI_CRASH_MARKER = "__HIVO_UNHANDLED_CRASH__"

_JS_IDENT_TOKEN_RE = re.compile(r"[A-Za-z_$][\w$]*")
_JS_REGEX_PREFIX_KEYWORDS = frozenset({
    "return",
    "case",
    "throw",
    "in",
    "of",
    "typeof",
    "void",
    "delete",
    "new",
    "yield",
    "await",
    "else",
    "do",
})
_JS_REGEX_PREFIX_PUNCT = frozenset({
    "=",
    "(",
    "[",
    "{",
    ",",
    ";",
    ":",
    "!",
    "&",
    "|",
    "?",
    "+",
    "-",
    "*",
    "%",
    "<",
    ">",
    "~",
    "^",
})

_CRASH_EXCEPTION_LINE_RE = re.compile(
    r"^\s*(?:UnhandledRejection:\s*)?"
    r"(?P<etype>NameError|UnboundLocalError|ReferenceError|SyntaxError|"
    r"IndentationError|ZeroDivisionError|TypeError)"
    r"(?::\s*(?P<emsg>.*))?$"
)
_UNCONDITIONAL_TYPEERROR_RE = re.compile(
    r"(?:\bis not a function\b"
    r"|\bis not a constructor\b"
    r"|Cannot read propert(?:y|ies) of (?:undefined|null)"
    r"|Cannot set propert(?:y|ies) of (?:undefined|null)"
    r"|Cannot convert undefined or null to object"
    r"|Cannot destructure property\b"
    r"|\bis not iterable\b"
    r"|\bobject is not subscriptable\b"
    r"|\bdoes not support item assignment\b"
    r"|\bcannot unpack\b"
    r"|\bunhashable type\b"
    r"|\bobject is not callable\b)"
)
_PY_FRAME_LINE_RE = re.compile(
    r'^\s*File\s+"(?P<path>[^"]+)",\s*line\s+(?P<line>\d+)'
)
_NODE_AT_PAREN_RE = re.compile(
    r"^\s*at\s+(?:async\s+)?.+?\((?P<loc>[^()]+)\)\s*$"
)
_NODE_AT_BARE_RE = re.compile(
    r"^\s*at\s+(?:async\s+)?(?P<loc>\S+)\s*$"
)
_LOC_LINE_COL_RE = re.compile(
    r"^(?P<path>.+?):(?P<line>\d+)(?::\d+)?$"
)

_SAFE_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,326}$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")

# Fallback scrubbers for temp directory paths when summarizing arbitrary SandboxProbeResult values.
_TEMP_PATH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"file:///[A-Za-z]:/[^\s\"'<>]*?/(?:Temp|tmp)/[^\s\"'<>\\/]+",
            re.IGNORECASE,
        ),
        "<sandbox>",
    ),
    (
        re.compile(
            r"[A-Za-z]:[\\/][^\s\"'<>]*?[\\/](?:Temp|tmp)[\\/][^\s\"'<>\\/]+",
            re.IGNORECASE,
        ),
        "<sandbox>",
    ),
    (
        re.compile(r"(?:/private)?/tmp/(?:hivo_sbx_|hivo_sandbox_|tmp)[A-Za-z0-9_.-]+"),
        "<sandbox>",
    ),
    (
        re.compile(r"(?:/private)?/var/folders/[^\s\"'<>:]+/T/(?:hivo_sbx_|hivo_sandbox_|tmp)[A-Za-z0-9_.-]+"),
        "<sandbox>",
    ),
)

_NODE_INTERNAL_FRAME_RE = re.compile(
    r"^\s*at\s+(?:.*?\(node:internal/[^\n]*|node:internal/[^\n]*|\[eval\]-wrapper:[^\n]*)$"
)
_NODE_VERSION_FOOTER_RE = re.compile(r"^Node\.js\s+v\d+\.\d+\.\d+\s*$")

_TRACEBACK_CRASH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"Traceback \(most recent call last\):"),
    re.compile(
        r"\b(?:IndexError|TypeError|ReferenceError|SyntaxError|IndentationError|"
        r"AttributeError|KeyError|NameError|ZeroDivisionError|ModuleNotFoundError|"
        r"ImportError|UnboundLocalError):"
    ),
    re.compile(r"Cannot read properties of (?:undefined|null)"),
)

_BROWSER_GLOBAL_PATTERNS: tuple[tuple[str, re.Pattern[str], re.Pattern[str]], ...] = (
    (
        "document",
        re.compile(r"(?<![.\w$])document\s*(?:\.|\[)"),
        re.compile(r"typeof\s+document\b"),
    ),
    (
        "window",
        re.compile(r"(?<![.\w$])window\s*(?:\.|\[)"),
        re.compile(r"typeof\s+window\b"),
    ),
    (
        "localStorage",
        re.compile(r"(?<![.\w$])localStorage\s*(?:\.|\[)"),
        re.compile(r"typeof\s+localStorage\b"),
    ),
    (
        "sessionStorage",
        re.compile(r"(?<![.\w$])sessionStorage\s*(?:\.|\[)"),
        re.compile(r"typeof\s+sessionStorage\b"),
    ),
)

# Self-contained stdlib harness executed inside the read-only Docker container via python3 -I -B -c.
_CONTAINER_HARNESS_SCRIPT = """\
import base64
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile

MAX_OUT = 2000
MAX_SEGMENTS = 4


def _truncate(text):
    if len(text) <= MAX_OUT:
        return text
    marker = "\\n...[truncated]...\\n"
    head = (MAX_OUT - len(marker)) // 2
    tail = MAX_OUT - len(marker) - head
    return text[:head] + marker + text[-tail:]


def _validate_path(rel_path):
    if not isinstance(rel_path, str) or not rel_path or len(rel_path) > 256:
        raise ValueError(f"Invalid relative path: {rel_path!r}")
    if "\\x00" in rel_path or "\\\\" in rel_path or ":" in rel_path or rel_path.startswith("/"):
        raise ValueError(f"Unsafe path rejected: {rel_path!r}")
    parts = rel_path.split("/")
    if not (1 <= len(parts) <= MAX_SEGMENTS):
        raise ValueError(f"Path exceeds max nested depth (3 subdirs): {rel_path!r}")
    for part in parts:
        if not part or part in (".", ".."):
            raise ValueError(f"Unsafe path segment in {rel_path!r}")
    return parts


def _main():
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        files_map = payload.get("files")
        language = payload.get("language")
        script = payload.get("script")
        per_run_timeout = float(payload.get("per_run_timeout", 5.0))
        if not isinstance(files_map, dict):
            raise ValueError("'files' must be a mapping")
        if language not in ("python", "javascript"):
            raise ValueError(f"Unsupported language: {language!r}")
        if not isinstance(script, str):
            raise ValueError("'script' must be a string")
        if per_run_timeout <= 0:
            raise ValueError("'per_run_timeout' must be positive")

        tmp_parent = "/tmp" if os.path.isdir("/tmp") else None
        with tempfile.TemporaryDirectory(dir=tmp_parent, prefix="hivo_sbx_") as raw_tmp:
            workdir = os.path.realpath(raw_tmp)
            seen_files = set()
            seen_dirs = set()
            for rel_path, b64_content in files_map.items():
                parts = _validate_path(rel_path)
                norm = "/".join(parts)
                if norm in seen_files or norm in seen_dirs:
                    raise ValueError(f"Conflicting sandbox path: {rel_path!r}")
                cur = workdir
                for idx, folder in enumerate(parts[:-1], start=1):
                    prefix = "/".join(parts[:idx])
                    if prefix in seen_files:
                        raise ValueError(f"File/directory collision at {prefix!r}")
                    seen_dirs.add(prefix)
                    cur = os.path.join(cur, folder)
                    if os.path.lexists(cur):
                        st = os.lstat(cur)
                        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                            raise ValueError(f"Symlink or non-directory rejected at {prefix!r}")
                    else:
                        os.mkdir(cur, 0o700)
                seen_files.add(norm)
                dest = os.path.join(cur, parts[-1])
                if os.path.realpath(dest) != os.path.join(workdir, *parts):
                    raise ValueError(f"Path escapes sandbox root: {rel_path!r}")
                if os.path.lexists(dest):
                    raise ValueError(f"Duplicate or symlink target rejected: {rel_path!r}")
                if not isinstance(b64_content, str):
                    raise ValueError(f"Invalid base64 payload for {rel_path!r}")
                data = base64.b64decode(b64_content.encode("ascii"), validate=True)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(dest, flags, 0o600)
                try:
                    view = memoryview(data)
                    written = 0
                    while written < len(view):
                        written += os.write(fd, view[written:])
                finally:
                    os.close(fd)

            if language == "python":
                cmd = ["/usr/bin/python3", "-E", "-s", "-B", "-c", script]
            else:
                cmd = ["/usr/bin/node", "-e", script]

            env = {
                "PATH": "/usr/bin:/bin",
                "LC_ALL": "C.UTF-8",
                "HOME": workdir,
                "TMPDIR": workdir,
                "PYTHONDONTWRITEBYTECODE": "1",
                "NO_COLOR": "1",
                "NODE_DISABLE_COLORS": "1",
            }
            proc = subprocess.Popen(
                cmd,
                cwd=workdir,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=(os.name != "nt"),
            )
            timed_out = False
            try:
                out_b, err_b = proc.communicate(timeout=per_run_timeout)
                rc = int(proc.returncode)
            except subprocess.TimeoutExpired:
                timed_out = True
                if os.name != "nt":
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    proc.kill()
                out_b, err_b = proc.communicate()
                rc = -1

            def _scrub(raw_bytes):
                txt = raw_bytes.decode("utf-8", errors="replace")
                for candidate in (workdir, raw_tmp):
                    if candidate:
                        txt = txt.replace(candidate + os.sep, "<sandbox>/")
                        txt = txt.replace(candidate + "/", "<sandbox>/")
                        txt = txt.replace(candidate, "<sandbox>")
                return _truncate(txt)

            sys.stdout.write(
                json.dumps(
                    {
                        "returncode": rc,
                        "stdout": _scrub(out_b),
                        "stderr": _scrub(err_b),
                        "timed_out": timed_out,
                        "error": None,
                    }
                )
            )
    except Exception as exc:
        sys.stdout.write(
            json.dumps(
                {
                    "returncode": -1,
                    "stdout": "",
                    "stderr": "",
                    "timed_out": False,
                    "error": f"{type(exc).__name__}: {exc}"[:500],
                }
            )
        )


_main()
"""

# Minimal stdlib pytest compatibility shim injected ONLY inside run_sandbox_probe
# (never inside verify_module_runtime so candidate code cannot depend on pytest).
_PYTEST_SHIM_SOURCE = """\
import builtins as _b, math as _m, re as _re, sys as _sys, types as _t
_abs_fn = _b.abs

class _RaisesCtx:
    def __init__(self, expected_exc, match=None):
        self._expected = expected_exc
        self._match = match
        self.value = None
        self.type = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None:
            raise AssertionError(f"DID NOT RAISE {self._expected!r}")
        if not issubclass(exc_type, self._expected):
            return False
        self.value = exc_val
        self.type = exc_type
        if self._match is not None and not _re.search(self._match, str(exc_val)):
            raise AssertionError(
                f"Regex pattern {self._match!r} does not match {str(exc_val)!r}."
            ) from None
        return True

def _raises(expected_exc, *args, match=None, **kwargs):
    ctx = _RaisesCtx(expected_exc, match=match)
    if not args:
        return ctx
    func = args[0]
    with ctx:
        func(*args[1:], **kwargs)
    return ctx

def _approx_eq(actual, expected, rel, abs_tol):
    if isinstance(expected, dict):
        if not isinstance(actual, dict) or set(actual.keys()) != set(expected.keys()):
            return False
        return all(_approx_eq(actual[k], expected[k], rel, abs_tol) for k in expected)
    if isinstance(expected, (list, tuple)):
        if not isinstance(actual, (list, tuple)) or len(actual) != len(expected):
            return False
        return all(_approx_eq(a, e, rel, abs_tol) for a, e in zip(actual, expected))
    try:
        a_f = float(actual)
        e_f = float(expected)
    except (TypeError, ValueError):
        return actual == expected
    if _m.isnan(a_f) or _m.isnan(e_f):
        return False
    if _m.isinf(a_f) or _m.isinf(e_f):
        return a_f == e_f
    r_tol = (rel * _abs_fn(e_f)) if rel is not None else 0.0
    a_tol = abs_tol if abs_tol is not None else 0.0
    tol = max(r_tol, a_tol)
    return _abs_fn(a_f - e_f) <= tol

class _Approx:
    def __init__(self, expected, rel=1e-6, abs_tol=1e-12):
        self.expected = expected
        self.rel = rel
        self.abs = abs_tol

    def __eq__(self, other):
        return _approx_eq(other, self.expected, self.rel, self.abs)

    def __ne__(self, other):
        return not self.__eq__(other)

    def __repr__(self):
        return f"approx({self.expected!r})"

def _approx(val, rel=1e-6, abs=1e-12):
    return _Approx(val, rel=rel, abs_tol=abs)

def _fail(reason=""):
    raise AssertionError(str(reason) if reason else "pytest.fail()")

_pytest_shim = _t.ModuleType("pytest")
_pytest_shim.raises = _raises
_pytest_shim.approx = _approx
_pytest_shim.fail = _fail
_sys.modules["pytest"] = _pytest_shim
"""

# Bootstrapper for LocalSubprocessSandboxExecutor (`python -I -B`) so cwd is on sys.path
# while preserving clean line numbers and SystemExit semantics.
_LOCAL_PYTHON_BOOTSTRAP = (
    "import os, sys\n"
    "_use_pytest = sys.argv.pop(1) == '1'\n"
    "_s = sys.argv.pop(1)\n"
    f"_SHIM = {_PYTEST_SHIM_SOURCE!r}\n"
    "def _hook(et, ev, tb):\n"
    "    import linecache, traceback\n"
    "    linecache.cache['<probe>'] = (len(_s), None, [l + '\\n' for l in _s.splitlines()], '<probe>')\n"
    "    if tb is not None and tb.tb_frame.f_code.co_filename == '<string>':\n"
    "        tb = tb.tb_next\n"
    "    traceback.print_exception(et, ev, tb)\n"
    "sys.excepthook = _hook\n"
    "sys.path.insert(0, os.getcwd())\n"
    "_g = {'__name__': '__main__'}\n"
    "if _use_pytest:\n"
    "    _sg = {}\n"
    "    exec(compile(_SHIM, '<pytest_shim>', 'exec'), _sg)\n"
    "    _g['pytest'] = _sg['_pytest_shim']\n"
    "exec(compile(_s, '<probe>', 'exec'), _g)\n"
)


def _build_python_probe_script(probe_source: str) -> str:
    """Wrap a Python probe for Docker/custom executors with `<probe>` linecache and `pytest` shim."""
    return (
        "import os, sys\n"
        f"_s = {probe_source!r}\n"
        f"_SHIM = {_PYTEST_SHIM_SOURCE!r}\n"
        "def _hook(et, ev, tb):\n"
        "    import linecache, traceback\n"
        "    linecache.cache['<probe>'] = (len(_s), None, [l + '\\n' for l in _s.splitlines()], '<probe>')\n"
        "    if tb is not None and tb.tb_frame.f_code.co_filename == '<string>':\n"
        "        tb = tb.tb_next\n"
        "    traceback.print_exception(et, ev, tb)\n"
        "sys.excepthook = _hook\n"
        "if os.getcwd() not in sys.path:\n"
        "    sys.path.insert(0, os.getcwd())\n"
        "_sg = {}\n"
        "exec(compile(_SHIM, '<pytest_shim>', 'exec'), _sg)\n"
        "_g = {'__name__': '__main__', 'pytest': _sg['_pytest_shim']}\n"
        "exec(compile(_s, '<probe>', 'exec'), _g)\n"
    )


@dataclass(frozen=True)
class SandboxProbeResult:
    """Result of executing a module check, CLI entrypoint, or probe in an isolated sandbox."""

    passed: bool
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    error: str | None = None


@runtime_checkable
class SandboxExecutor(Protocol):
    """Execution backend contract for running Python or JavaScript inside a sandbox."""

    def execute(
        self,
        files: Mapping[str, bytes],
        language: Literal["python", "javascript"],
        script: str,
    ) -> SandboxProbeResult: ...


def _truncate_output(text: str, limit: int = MAX_SANDBOX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    marker = "\n...[truncated]...\n"
    if limit <= len(marker) + 4:
        return text[:limit]
    head = (limit - len(marker)) // 2
    tail = limit - len(marker) - head
    return text[:head] + marker + text[-tail:]


def _sanitize_temp_paths(text: str, extra_roots: tuple[str, ...] = ()) -> str:
    if not text:
        return ""
    cleaned = text
    for root in extra_roots:
        if not root:
            continue
        variants = {
            root,
            os.path.realpath(root),
            root.replace("\\", "/"),
            os.path.realpath(root).replace("\\", "/"),
        }
        for variant in sorted(variants, key=len, reverse=True):
            if not variant:
                continue
            cleaned = cleaned.replace("file:///" + variant.lstrip("/"), "<sandbox>")
            cleaned = cleaned.replace(variant + "\\", "<sandbox>/")
            cleaned = cleaned.replace(variant + "/", "<sandbox>/")
            cleaned = cleaned.replace(variant, "<sandbox>")
    for pattern, replacement in _TEMP_PATH_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    cleaned = cleaned.replace("<sandbox>\\", "<sandbox>/")
    return cleaned


def _validate_relative_sandbox_path(rel_path: str) -> tuple[str, ...]:
    if not isinstance(rel_path, str) or not rel_path or len(rel_path) > 256:
        raise ValueError(f"Invalid sandbox file path: {rel_path!r}")
    if (
        "\x00" in rel_path
        or "\\" in rel_path
        or ":" in rel_path
        or rel_path.startswith("/")
        or _WIN_DRIVE_RE.match(rel_path)
    ):
        raise ValueError(f"Unsafe sandbox path rejected: {rel_path!r}")
    parts = tuple(rel_path.split("/"))
    if not (1 <= len(parts) <= MAX_PATH_SEGMENTS):
        raise ValueError(
            f"Sandbox path {rel_path!r} exceeds maximum depth of 3 nested subdirectories."
        )
    for part in parts:
        if not part or part in (".", ".."):
            raise ValueError(f"Unsafe path segment in {rel_path!r}")
    return parts


def _validate_files_mapping(files: Mapping[str, bytes]) -> dict[str, bytes]:
    if not isinstance(files, Mapping):
        raise ValueError("Sandbox 'files' must be a mapping of relative path -> bytes.")
    validated: dict[str, bytes] = {}
    seen_lower_files: set[str] = set()
    seen_lower_dirs: set[str] = set()
    for rel_path, content in files.items():
        parts = _validate_relative_sandbox_path(rel_path)
        if isinstance(content, bytearray):
            raw = bytes(content)
        elif isinstance(content, bytes):
            raw = content
        else:
            raise ValueError(f"Content for {rel_path!r} must be bytes.")
        norm = "/".join(parts)
        norm_lower = norm.lower()
        if norm_lower in seen_lower_files or norm_lower in seen_lower_dirs:
            raise ValueError(f"Conflicting or duplicate sandbox path: {rel_path!r}")
        for idx in range(1, len(parts)):
            dir_key = "/".join(parts[:idx]).lower()
            if dir_key in seen_lower_files:
                raise ValueError(f"File/directory collision on sandbox path: {rel_path!r}")
            seen_lower_dirs.add(dir_key)
        seen_lower_files.add(norm_lower)
        validated[norm] = raw
    return validated


def _stage_files_into_directory(base_dir: Path, validated_files: Mapping[str, bytes]) -> None:
    resolved_root = base_dir.resolve()
    if base_dir.is_symlink():
        raise ValueError("Sandbox root directory must not be a symlink.")
    for norm_path, raw_bytes in validated_files.items():
        parts = norm_path.split("/")
        cur = resolved_root
        for folder in parts[:-1]:
            cur = cur / folder
            if cur.exists() or cur.is_symlink():
                st = cur.lstat()
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                    raise ValueError(f"Unsafe symlink or non-directory at {norm_path!r}")
            else:
                cur.mkdir(mode=0o700)
        dest = cur / parts[-1]
        if dest.exists() or dest.is_symlink():
            raise ValueError(f"Destination already exists or is symlink: {norm_path!r}")
        if not dest.resolve().is_relative_to(resolved_root):
            raise ValueError(f"Sandbox path escapes root directory: {norm_path!r}")
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        fd = os.open(dest, flags, 0o600)
        try:
            view = memoryview(raw_bytes)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
        finally:
            os.close(fd)


class DockerSandboxExecutor:
    """Hardened network-isolated, read-only rootfs Docker sandbox executor."""

    def __init__(
        self,
        image: str = DEFAULT_SANDBOX_IMAGE,
        timeout_sec: float = 15.0,
        *,
        per_run_timeout_sec: float = 5.0,
    ) -> None:
        if not isinstance(image, str) or not _SAFE_IMAGE_RE.fullmatch(image):
            raise ValueError(f"Invalid Docker image reference: {image!r}")
        if timeout_sec <= 0:
            raise ValueError("timeout_sec must be positive.")
        if per_run_timeout_sec <= 0:
            raise ValueError("per_run_timeout_sec must be positive.")
        self.image = image
        self.timeout_sec = float(timeout_sec)
        self.per_run_timeout_sec = float(per_run_timeout_sec)

    def build_command(self) -> list[str]:
        """Construct the locked-down `docker run` argv list."""
        return [
            "docker",
            "run",
            "--rm",
            "--pull",
            "never",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "64",
            "--memory",
            "256m",
            "--cpus",
            "1",
            "--user",
            "65534:65534",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=24m,mode=1777",
            "-i",
            "--entrypoint",
            "/usr/bin/python3",
            self.image,
            "-I",
            "-B",
            "-c",
            _CONTAINER_HARNESS_SCRIPT,
        ]

    def execute(
        self,
        files: Mapping[str, bytes],
        language: Literal["python", "javascript"],
        script: str,
        *,
        timeout_sec: float | None = None,
    ) -> SandboxProbeResult:
        if language not in ("python", "javascript"):
            return SandboxProbeResult(
                passed=False,
                returncode=-1,
                stdout="",
                stderr="",
                timed_out=False,
                error=f"Unsupported language: {language!r}",
            )
        if not isinstance(script, str):
            return SandboxProbeResult(
                passed=False,
                returncode=-1,
                stdout="",
                stderr="",
                timed_out=False,
                error="Sandbox script must be a string.",
            )
        try:
            validated_files = _validate_files_mapping(files)
        except ValueError as exc:
            return SandboxProbeResult(
                passed=False,
                returncode=-1,
                stdout="",
                stderr="",
                timed_out=False,
                error=str(exc),
            )

        if timeout_sec is not None and timeout_sec <= 0:
            return SandboxProbeResult(
                passed=False,
                returncode=-1,
                stdout="",
                stderr="",
                timed_out=True,
                error=None,
            )

        effective_timeout = (
            min(self.timeout_sec, float(timeout_sec))
            if timeout_sec is not None
            else self.timeout_sec
        )
        effective_per_run = (
            min(self.per_run_timeout_sec, float(timeout_sec))
            if timeout_sec is not None
            else self.per_run_timeout_sec
        )

        payload_bytes = json.dumps(
            {
                "files": {
                    path: base64.b64encode(raw).decode("ascii")
                    for path, raw in sorted(validated_files.items())
                },
                "language": language,
                "script": script,
                "per_run_timeout": effective_per_run,
            },
            separators=(",", ":"),
        ).encode("utf-8")

        cmd = self.build_command()
        try:
            completed = subprocess.run(
                cmd,
                input=payload_bytes,
                capture_output=True,
                timeout=effective_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raw_out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            raw_err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return SandboxProbeResult(
                passed=False,
                returncode=-1,
                stdout=_truncate_output(_sanitize_temp_paths(raw_out)),
                stderr=_truncate_output(_sanitize_temp_paths(raw_err)),
                timed_out=True,
                error=None,
            )
        except OSError as exc:
            return SandboxProbeResult(
                passed=False,
                returncode=-1,
                stdout="",
                stderr="",
                timed_out=False,
                error=f"docker_unavailable: {exc}",
            )

        stdout_text = completed.stdout.decode("utf-8", errors="replace")
        stderr_text = completed.stderr.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(stdout_text)
            if not isinstance(parsed, dict):
                raise ValueError("Harness output is not a JSON object.")
        except (ValueError, TypeError):
            err_detail = _truncate_output(_sanitize_temp_paths(stderr_text.strip() or stdout_text.strip()))
            return SandboxProbeResult(
                passed=False,
                returncode=completed.returncode if completed.returncode != 0 else -1,
                stdout="",
                stderr=err_detail,
                timed_out=False,
                error=f"docker_execution_failed (exit {completed.returncode})",
            )

        rc = int(parsed.get("returncode", -1))
        timed_out = bool(parsed.get("timed_out", False))
        error = parsed.get("error")
        error_str = str(error) if error is not None else None
        out = _truncate_output(_sanitize_temp_paths(str(parsed.get("stdout", ""))))
        err = _truncate_output(_sanitize_temp_paths(str(parsed.get("stderr", ""))))
        return SandboxProbeResult(
            passed=(rc == 0 and not timed_out and error_str is None),
            returncode=rc,
            stdout=out,
            stderr=err,
            timed_out=timed_out,
            error=error_str,
        )


class LocalSubprocessSandboxExecutor:
    """Offline temporary-directory subprocess sandbox for fast unit tests without Docker."""

    def __init__(
        self,
        timeout_sec: float = 5.0,
        *,
        python_executable: str | None = None,
        node_executable: str | None = None,
    ) -> None:
        if timeout_sec <= 0:
            raise ValueError("timeout_sec must be positive.")
        self.timeout_sec = float(timeout_sec)
        self._python_executable = python_executable
        self._node_executable = node_executable

    def execute(
        self,
        files: Mapping[str, bytes],
        language: Literal["python", "javascript"],
        script: str,
        *,
        timeout_sec: float | None = None,
        inject_pytest_shim: bool = False,
    ) -> SandboxProbeResult:
        if language not in ("python", "javascript"):
            return SandboxProbeResult(
                passed=False,
                returncode=-1,
                stdout="",
                stderr="",
                timed_out=False,
                error=f"Unsupported language: {language!r}",
            )
        if not isinstance(script, str):
            return SandboxProbeResult(
                passed=False,
                returncode=-1,
                stdout="",
                stderr="",
                timed_out=False,
                error="Sandbox script must be a string.",
            )
        try:
            validated_files = _validate_files_mapping(files)
        except ValueError as exc:
            return SandboxProbeResult(
                passed=False,
                returncode=-1,
                stdout="",
                stderr="",
                timed_out=False,
                error=str(exc),
            )

        if timeout_sec is not None and timeout_sec <= 0:
            return SandboxProbeResult(
                passed=False,
                returncode=-1,
                stdout="",
                stderr="",
                timed_out=True,
                error=None,
            )
        effective_timeout = (
            min(self.timeout_sec, float(timeout_sec))
            if timeout_sec is not None
            else self.timeout_sec
        )

        if language == "python":
            exe = self._python_executable or sys.executable
            if not exe:
                return SandboxProbeResult(
                    passed=False,
                    returncode=-1,
                    stdout="",
                    stderr="",
                    timed_out=False,
                    error="Python executable unavailable.",
                )
            cmd = [
                exe,
                "-I",
                "-B",
                "-c",
                _LOCAL_PYTHON_BOOTSTRAP,
                "1" if inject_pytest_shim else "0",
                script,
            ]
        else:
            exe = self._node_executable or shutil.which("node")
            if not exe:
                return SandboxProbeResult(
                    passed=False,
                    returncode=-1,
                    stdout="",
                    stderr="",
                    timed_out=False,
                    error="Node.js executable unavailable.",
                )
            cmd = [exe, "-e", script]

        with TemporaryDirectory(prefix="hivo_sandbox_", ignore_cleanup_errors=True) as tmp_dir:
            tmp_path = Path(tmp_dir)
            try:
                _stage_files_into_directory(tmp_path, validated_files)
            except (OSError, ValueError) as exc:
                return SandboxProbeResult(
                    passed=False,
                    returncode=-1,
                    stdout="",
                    stderr="",
                    timed_out=False,
                    error=str(exc),
                )

            resolved_tmp = str(tmp_path.resolve())
            env: dict[str, str] = {
                "HOME": resolved_tmp,
                "USERPROFILE": resolved_tmp,
                "TMPDIR": resolved_tmp,
                "TEMP": resolved_tmp,
                "TMP": resolved_tmp,
                "LC_ALL": "C.UTF-8",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
                "NO_COLOR": "1",
                "NODE_DISABLE_COLORS": "1",
            }
            for passthrough_key in ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE"):
                val = os.environ.get(passthrough_key)
                if val is not None:
                    env[passthrough_key] = val

            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=resolved_tmp,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=(os.name != "nt"),
                )
            except OSError as exc:
                return SandboxProbeResult(
                    passed=False,
                    returncode=-1,
                    stdout="",
                    stderr="",
                    timed_out=False,
                    error=f"subprocess_unavailable: {exc}",
                )

            timed_out = False
            try:
                out_bytes, err_bytes = proc.communicate(timeout=effective_timeout)
                returncode = int(proc.returncode)
            except subprocess.TimeoutExpired:
                timed_out = True
                if os.name != "nt":
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    proc.kill()
                out_bytes, err_bytes = proc.communicate()
                returncode = -1

            roots = (resolved_tmp, tmp_dir)
            stdout_clean = _truncate_output(
                _sanitize_temp_paths(out_bytes.decode("utf-8", errors="replace"), extra_roots=roots)
            )
            stderr_clean = _truncate_output(
                _sanitize_temp_paths(err_bytes.decode("utf-8", errors="replace"), extra_roots=roots)
            )
            return SandboxProbeResult(
                passed=(returncode == 0 and not timed_out),
                returncode=returncode,
                stdout=stdout_clean,
                stderr=stderr_clean,
                timed_out=timed_out,
                error=None,
            )


def _strip_js_comments_and_strings(source: str) -> str:
    """Strip JS comments and string literal text while keeping code & `${...}` template expressions."""
    out: list[str] = []
    i = 0
    n = len(source)
    state = "code"
    template_brace_stack: list[int] = []

    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""

        if state == "code":
            if ch == "/" and nxt == "/":
                state = "line_comment"
                out.append("  ")
                i += 2
                continue
            if ch == "/" and nxt == "*":
                state = "block_comment"
                out.append("  ")
                i += 2
                continue
            if ch == "'":
                state = "single_quote"
                out.append("''")
                i += 1
                continue
            if ch == '"':
                state = "double_quote"
                out.append('""')
                i += 1
                continue
            if ch == "`":
                state = "template"
                out.append("`")
                i += 1
                continue
            if ch == "{" and template_brace_stack:
                template_brace_stack[-1] += 1
            elif ch == "}" and template_brace_stack:
                template_brace_stack[-1] -= 1
                if template_brace_stack[-1] == 0:
                    template_brace_stack.pop()
                    state = "template"
                    out.append("}")
                    i += 1
                    continue
            out.append(ch)
            i += 1
        elif state == "line_comment":
            if ch == "\n":
                state = "code"
                out.append("\n")
            i += 1
        elif state == "block_comment":
            if ch == "*" and nxt == "/":
                state = "code"
                out.append(" ")
                i += 2
                continue
            if ch == "\n":
                out.append("\n")
            i += 1
        elif state == "single_quote":
            if ch == "\\":
                i += 2
                continue
            if ch == "'":
                state = "code"
            elif ch == "\n":
                out.append("\n")
            i += 1
        elif state == "double_quote":
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                state = "code"
            elif ch == "\n":
                out.append("\n")
            i += 1
        elif state == "template":
            if ch == "\\":
                i += 2
                continue
            if ch == "$" and nxt == "{":
                template_brace_stack.append(1)
                state = "code"
                out.append("${")
                i += 2
                continue
            if ch == "`":
                state = "code"
                out.append("`")
            elif ch == "\n":
                out.append("\n")
            i += 1

    return "".join(out)


def _has_unguarded_browser_dom_usage(js_source: str) -> bool:
    """Return True if JS code references browser DOM/storage globals without a `typeof` guard."""
    code_only = _strip_js_comments_and_strings(js_source)
    for _name, usage_re, guard_re in _BROWSER_GLOBAL_PATTERNS:
        if usage_re.search(code_only) and not guard_re.search(code_only):
            return True
    return False


def _tokenize_js_for_requires(source: str) -> list[tuple[str, str]]:
    """Tokenize JS code skipping comments and regex literals while preserving string literals."""
    tokens: list[tuple[str, str]] = []
    i = 0
    n = len(source)
    template_brace_stack: list[int] = []

    def _can_start_regex() -> bool:
        if not tokens:
            return True
        prev_kind, prev_val = tokens[-1]
        if prev_kind == "punct" and prev_val in _JS_REGEX_PREFIX_PUNCT:
            return True
        if prev_kind == "ident" and prev_val in _JS_REGEX_PREFIX_KEYWORDS:
            return True
        return False

    while i < n:
        ch = source[i]
        if ch in " \t\r\n":
            i += 1
            continue
        nxt = source[i + 1] if i + 1 < n else ""

        if ch == "/" and nxt == "/":
            nl = source.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "/" and nxt == "*":
            end_c = source.find("*/", i + 2)
            i = n if end_c == -1 else end_c + 2
            continue

        if ch in ("'", '"'):
            quote = ch
            i += 1
            buf: list[str] = []
            while i < n:
                c = source[i]
                if c == "\\" and i + 1 < n:
                    buf.append(source[i + 1])
                    i += 2
                    continue
                if c == quote or c == "\n":
                    i += 1
                    break
                buf.append(c)
                i += 1
            tokens.append(("string", "".join(buf)))
            continue

        if ch == "`" or (ch == "}" and template_brace_stack and template_brace_stack[-1] == 1):
            if ch == "}":
                template_brace_stack.pop()
                tokens.append(("punct", "}"))
            i += 1
            buf = []
            interpolated = ch == "}"
            while i < n:
                c = source[i]
                if c == "\\" and i + 1 < n:
                    buf.append(source[i + 1])
                    i += 2
                    continue
                if c == "$" and i + 1 < n and source[i + 1] == "{":
                    template_brace_stack.append(1)
                    tokens.append(("punct", "${"))
                    interpolated = True
                    i += 2
                    break
                if c == "`":
                    i += 1
                    if not interpolated:
                        tokens.append(("string", "".join(buf)))
                    else:
                        tokens.append(("template_end", ""))
                    break
                buf.append(c)
                i += 1
            continue

        if ch == "/" and _can_start_regex():
            j = i + 1
            in_char_class = False
            closed = False
            while j < n:
                rc = source[j]
                if rc == "\n":
                    break
                if rc == "\\" and j + 1 < n:
                    j += 2
                    continue
                if rc == "[":
                    in_char_class = True
                elif rc == "]" and in_char_class:
                    in_char_class = False
                elif rc == "/" and not in_char_class:
                    closed = True
                    j += 1
                    while j < n and source[j].isalpha():
                        j += 1
                    break
                j += 1
            if closed:
                tokens.append(("regex", ""))
                i = j
                continue

        id_match = _JS_IDENT_TOKEN_RE.match(source, i)
        if id_match is not None:
            tokens.append(("ident", id_match.group(0)))
            i = id_match.end()
            continue

        if source.startswith("...", i):
            tokens.append(("punct", "..."))
            i += 3
            continue

        if ch == "{" and template_brace_stack:
            template_brace_stack[-1] += 1
        elif ch == "}" and template_brace_stack:
            template_brace_stack[-1] -= 1

        tokens.append(("punct", ch))
        i += 1

    return tokens


def _extract_destructured_prop_names(pattern_tokens: Sequence[tuple[str, str]]) -> tuple[str, ...]:
    """Extract top-level property keys without default values from a JS `{ ... }` binding pattern."""
    entries: list[list[tuple[str, str]]] = []
    cur: list[tuple[str, str]] = []
    depth = 0
    for kind, val in pattern_tokens:
        if kind == "punct" and val in ("{", "[", "(", "${"):
            depth += 1
            cur.append((kind, val))
        elif kind == "punct" and val in ("}", "]", ")"):
            depth = max(0, depth - 1)
            cur.append((kind, val))
        elif kind == "punct" and val == "," and depth == 0:
            if cur:
                entries.append(cur)
                cur = []
        else:
            cur.append((kind, val))
    if cur:
        entries.append(cur)

    props: list[str] = []
    for item in entries:
        if not item:
            continue
        if item[0] == ("punct", "...") or item[0] == ("punct", "["):
            continue
        has_default = False
        colon_idx: int | None = None
        inner = 0
        for idx, (kind, val) in enumerate(item):
            if kind == "punct" and val in ("{", "[", "(", "${"):
                inner += 1
            elif kind == "punct" and val in ("}", "]", ")"):
                inner = max(0, inner - 1)
            elif inner == 0 and kind == "punct":
                if val == "=":
                    has_default = True
                    break
                if val == ":" and colon_idx is None:
                    colon_idx = idx
        if has_default:
            continue
        key_slice = item[:colon_idx] if colon_idx is not None else item
        if len(key_slice) == 1 and key_slice[0][0] in ("ident", "string"):
            prop_name = key_slice[0][1]
            if prop_name and prop_name not in props:
                props.append(prop_name)
    return tuple(props)


def _extract_top_level_builtin_destructurings(
    js_source: str,
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Extract `(builtin_specifier, (prop, ...))` for top-level `const|let|var { ... } = require('<builtin>')`."""
    tokens = _tokenize_js_for_requires(js_source)
    n = len(tokens)
    brace_depth = 0
    paren_depth = 0
    bracket_depth = 0
    in_decl = False
    found: dict[str, list[str]] = {}

    i = 0
    while i < n:
        kind, val = tokens[i]
        top_level = brace_depth == 0 and paren_depth == 0 and bracket_depth == 0

        if top_level and kind == "ident" and val in ("const", "let", "var"):
            prev = tokens[i - 1] if i > 0 else None
            if prev != ("punct", "."):
                in_decl = True
                i += 1
                continue

        if top_level and in_decl:
            if kind == "punct" and val == ";":
                in_decl = False
                i += 1
                continue
            if kind == "ident" and val in (
                "function",
                "class",
                "if",
                "for",
                "while",
                "switch",
                "try",
                "return",
                "throw",
                "import",
                "export",
            ):
                in_decl = False

        if top_level and in_decl and kind == "punct" and val == "{":
            j = i + 1
            inner_brace = 1
            while j < n and inner_brace > 0:
                tk, tv = tokens[j]
                if tk == "punct" and tv in ("{", "${"):
                    inner_brace += 1
                elif tk == "punct" and tv == "}":
                    inner_brace -= 1
                j += 1
            if inner_brace == 0 and j + 4 < n:
                pattern_tokens = tokens[i + 1 : j - 1]
                t_eq, t_req, t_lp, t_arg, t_rp = tokens[j : j + 5]
                if (
                    t_eq == ("punct", "=")
                    and t_req == ("ident", "require")
                    and t_lp == ("punct", "(")
                    and t_arg[0] == "string"
                    and t_rp == ("punct", ")")
                ):
                    spec = t_arg[1].strip()
                    if (
                        spec
                        and not spec.startswith((".", "/", "\\", "file:"))
                        and "\\" not in spec
                    ):
                        props = _extract_destructured_prop_names(pattern_tokens)
                        if props:
                            bucket = found.setdefault(spec, [])
                            for p in props:
                                if p not in bucket:
                                    bucket.append(p)
                    i = j + 5
                    continue

        if kind == "punct":
            if val in ("{", "${"):
                brace_depth += 1
            elif val == "}":
                brace_depth = max(0, brace_depth - 1)
            elif val == "(":
                paren_depth += 1
            elif val == ")":
                paren_depth = max(0, paren_depth - 1)
            elif val == "[":
                bracket_depth += 1
            elif val == "]":
                bracket_depth = max(0, bracket_depth - 1)
        i += 1

    return tuple((spec, tuple(props)) for spec, props in found.items() if props)


def _detect_runtime_language(target_file: str, cert: ArtifactCertificate) -> Literal["python", "javascript"] | None:
    lower_path = target_file.lower()
    if lower_path.endswith(".py") or cert.language == "python":
        return "python"
    if lower_path.endswith((".js", ".cjs", ".mjs")) or cert.language == "javascript":
        return "javascript"
    return None


def _build_python_import_check_script(target_file: str, exports: tuple[str, ...]) -> str:
    rel = target_file.strip("/")
    dotted: str | None = None
    if rel.endswith("/__init__.py"):
        candidate = rel[: -len("/__init__.py")].replace("/", ".")
        if candidate and all(seg.isidentifier() for seg in candidate.split(".")):
            dotted = candidate
    elif rel.endswith(".py") and rel != "__init__.py":
        candidate = rel[:-3].replace("/", ".")
        if candidate and all(seg.isidentifier() for seg in candidate.split(".")):
            dotted = candidate

    return (
        "import importlib, importlib.util, json, os, sys, traceback\n"
        f"_target = {json.dumps(rel)}\n"
        f"_dotted = {json.dumps(dotted)}\n"
        f"_exports = {json.dumps(list(exports))}\n"
        "_abs = os.path.abspath(_target)\n"
        "_dir = os.path.dirname(_abs)\n"
        "_cwd = os.getcwd()\n"
        "if _cwd not in sys.path:\n"
        "    sys.path.insert(0, _cwd)\n"
        "if _dir != _cwd and _dir not in sys.path:\n"
        "    sys.path.append(_dir)\n"
        "try:\n"
        "    if _dotted is not None:\n"
        "        _mod = importlib.import_module(_dotted)\n"
        "    else:\n"
        "        _spec = importlib.util.spec_from_file_location('_sandbox_target', _abs)\n"
        "        if _spec is None or _spec.loader is None:\n"
        "            raise ImportError(f'Unable to resolve module spec for {_target}')\n"
        "        _mod = importlib.util.module_from_spec(_spec)\n"
        "        sys.modules['_sandbox_target'] = _mod\n"
        "        _spec.loader.exec_module(_mod)\n"
        "except BaseException as _exc:\n"
        f"    sys.stderr.write({json.dumps(_IMPORT_ERROR_MARKER + chr(10))})\n"
        "    traceback.print_exception(type(_exc), _exc, _exc.__traceback__, file=sys.stderr)\n"
        "    sys.exit(2)\n"
        "_missing = [name for name in _exports if not hasattr(_mod, name)]\n"
        "if _missing:\n"
        f"    sys.stderr.write({json.dumps(_MISSING_PY_EXPORTS_MARKER)} + json.dumps(_missing))\n"
        "    sys.exit(3)\n"
    )


def _collect_browser_preload_js_files(
    files: Mapping[str, bytes],
    target_file: str,
) -> tuple[str, ...]:
    """Return non-DOM `.js` sibling paths in `files` to preload before importing `target_file`."""
    target_norm = target_file.replace("\\", "/").lstrip("./")
    preloads: list[str] = []
    for rel_path, raw_bytes in files.items():
        if not isinstance(rel_path, str) or not isinstance(raw_bytes, (bytes, bytearray)):
            continue
        norm = rel_path.replace("\\", "/").lstrip("./")
        if not norm or norm == target_norm:
            continue
        if not norm.lower().endswith((".js", ".cjs", ".mjs")):
            continue
        other_text = bytes(raw_bytes).decode("utf-8", errors="replace")
        if _has_unguarded_browser_dom_usage(other_text):
            continue
        preloads.append(norm)
    return tuple(preloads)


def _build_js_builtin_destructuring_snippet(
    builtin_destructurings: tuple[tuple[str, tuple[str, ...]], ...],
    *,
    set_check_done: bool,
) -> str:
    if not builtin_destructurings:
        return ""
    serialized = [[spec, list(props)] for spec, props in builtin_destructurings]
    done_stmt = "      checkDone = true;\n" if set_check_done else ""
    return (
        f"  const builtinChecks = {json.dumps(serialized)};\n"
        "  const brokenBuiltins = [];\n"
        "  for (const [builtinName, props] of builtinChecks) {\n"
        "    let bMod;\n"
        "    try {\n"
        "      bMod = require(builtinName);\n"
        "    } catch (_) {\n"
        "      continue;\n"
        "    }\n"
        "    for (const prop of props) {\n"
        "      if (bMod === null || bMod === undefined || typeof bMod[prop] === 'undefined') {\n"
        "        brokenBuiltins.push({\n"
        "          builtin: builtinName,\n"
        "          prop,\n"
        "          hasGlobal: typeof globalThis[prop] !== 'undefined',\n"
        "        });\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "  if (brokenBuiltins.length > 0) {\n"
        f"{done_stmt}"
        f"    process.stderr.write({json.dumps(_BROKEN_JS_BUILTIN_MARKER)} + JSON.stringify(brokenBuiltins));\n"
        "    process.exit(4);\n"
        "  }\n"
    )


def _format_broken_js_builtin_issues(target_file: str, raw_payload: str) -> list[str]:
    issues: list[str] = []
    try:
        parsed = json.loads(raw_payload.strip())
    except ValueError:
        return issues
    if not isinstance(parsed, list):
        return issues
    for item in parsed:
        if not isinstance(item, Mapping):
            continue
        builtin_name = str(item.get("builtin") or "").strip()
        prop = str(item.get("prop") or "").strip()
        if not builtin_name or not prop:
            continue
        has_global = bool(item.get("hasGlobal", False))
        hint = (
            f"use global {prop} or a valid export"
            if has_global
            else f"use a valid export from '{builtin_name}'"
        )
        issues.append(
            f"Broken builtin destructuring in '{target_file}': "
            f"require('{builtin_name}').{prop} is undefined ({hint})."
        )
    return issues


def _build_js_import_check_script(
    target_file: str,
    exports: tuple[str, ...],
    namespaces: tuple[str, ...],
    preload_files: tuple[str, ...] = (),
    builtin_destructurings: tuple[tuple[str, tuple[str, ...]], ...] = (),
    require_commonjs_exports: bool = False,
) -> str:
    rel = target_file.replace("\\", "/").lstrip("./")
    clean_preloads = [p.replace("\\", "/").lstrip("./") for p in preload_files if p]
    builtin_snippet = _build_js_builtin_destructuring_snippet(
        builtin_destructurings,
        set_check_done=True,
    )
    return (
        "const path = require('node:path');\n"
        "const { pathToFileURL } = require('node:url');\n"
        f"const targetRel = './' + {json.dumps(rel)};\n"
        f"const preloadRels = {json.dumps(clean_preloads)}.map((p) => './' + p);\n"
        f"const expectedExports = {json.dumps(list(exports))};\n"
        f"const expectedNamespaces = {json.dumps(list(namespaces))};\n"
        f"const requireCommonJsExports = {json.dumps(bool(require_commonjs_exports))};\n"
        "const beforeKeys = new Set(Reflect.ownKeys(globalThis));\n"
        "const beforeVals = new Map();\n"
        "for (const key of [...expectedExports, ...expectedNamespaces]) {\n"
        "  const rootKey = key.split('.')[0];\n"
        "  beforeVals.set(rootKey, globalThis[rootKey]);\n"
        "}\n"
        "let checkDone = false;\n"
        "process.on('exit', (code) => {\n"
        "  if (!checkDone) {\n"
        f"    process.stderr.write({json.dumps(_IMPORT_ERROR_MARKER + chr(10))} + 'Premature process.exit(' + code + ') during module load.\\n');\n"
        "    process.exitCode = 2;\n"
        "  }\n"
        "});\n"
        "(async () => {\n"
        f"{builtin_snippet}"
        "  if (preloadRels.length > 0) {\n"
        "    const origOutWrite = process.stdout.write;\n"
        "    const origErrWrite = process.stderr.write;\n"
        "    const origExit = process.exit;\n"
        "    const preloadExitToken = Symbol('preloadExit');\n"
        "    async function tryPreloadOne(relPath) {\n"
        "      try {\n"
        "        require(relPath);\n"
        "        return true;\n"
        "      } catch (err) {\n"
        "        if (err === preloadExitToken) return false;\n"
        "        const msg = err && err.message ? err.message : '';\n"
        "        if (err && (err.code === 'ERR_REQUIRE_ESM' || /Unexpected token 'export'|Cannot use import statement/.test(msg))) {\n"
        "          try {\n"
        "            await import(pathToFileURL(path.resolve(relPath)).href);\n"
        "            return true;\n"
        "          } catch (_) {\n"
        "            return false;\n"
        "          }\n"
        "        }\n"
        "        return false;\n"
        "      }\n"
        "    }\n"
        "    process.stdout.write = () => true;\n"
        "    process.stderr.write = () => true;\n"
        "    process.exit = () => { throw preloadExitToken; };\n"
        "    try {\n"
        "      const retryRels = [];\n"
        "      for (const relPath of preloadRels) {\n"
        "        if (!(await tryPreloadOne(relPath))) {\n"
        "          retryRels.push(relPath);\n"
        "        }\n"
        "      }\n"
        "      for (const relPath of retryRels) {\n"
        "        try { delete require.cache[path.resolve(relPath)]; } catch (_) {}\n"
        "        await tryPreloadOne(relPath);\n"
        "      }\n"
        "    } finally {\n"
        "      process.stdout.write = origOutWrite;\n"
        "      process.stderr.write = origErrWrite;\n"
        "      process.exit = origExit;\n"
        "    }\n"
        "    try { delete require.cache[path.resolve(targetRel)]; } catch (_) {}\n"
        "  }\n"
        "  let mod;\n"
        "  try {\n"
        "    mod = require(targetRel);\n"
        "  } catch (err) {\n"
        "    const msg = err && err.message ? err.message : '';\n"
        "    if (err && (err.code === 'ERR_REQUIRE_ESM' || /Unexpected token 'export'|Cannot use import statement/.test(msg))) {\n"
        "      try {\n"
        "        mod = await import(pathToFileURL(path.resolve(targetRel)).href);\n"
        "      } catch (esmErr) {\n"
        "        checkDone = true;\n"
        f"        process.stderr.write({json.dumps(_IMPORT_ERROR_MARKER + chr(10))} + (esmErr && esmErr.stack ? esmErr.stack : String(esmErr)) + '\\n');\n"
        "        process.exit(2);\n"
        "      }\n"
        "    } else {\n"
        "      checkDone = true;\n"
        f"      process.stderr.write({json.dumps(_IMPORT_ERROR_MARKER + chr(10))} + (err && err.stack ? err.stack : String(err)) + '\\n');\n"
        "      process.exit(2);\n"
        "    }\n"
        "  }\n"
        "  function hasNewGlobal(rootName) {\n"
        "    if (!beforeKeys.has(rootName) && Reflect.ownKeys(globalThis).includes(rootName)) {\n"
        "      return globalThis[rootName] !== undefined;\n"
        "    }\n"
        "    return globalThis[rootName] !== undefined && globalThis[rootName] !== beforeVals.get(rootName);\n"
        "  }\n"
        "  function resolveDotted(root, dotted) {\n"
        "    let cur = root;\n"
        "    for (const seg of dotted.split('.')) {\n"
        "      if (cur === null || cur === undefined) return false;\n"
        "      if (!(seg in Object(cur)) && cur[seg] === undefined) return false;\n"
        "      cur = cur[seg];\n"
        "    }\n"
        "    return cur !== undefined;\n"
        "  }\n"
        "  function getDottedValue(root, dotted) {\n"
        "    let cur = root;\n"
        "    for (const seg of dotted.split('.')) {\n"
        "      if (cur === null || cur === undefined) return undefined;\n"
        "      cur = cur[seg];\n"
        "    }\n"
        "    return cur;\n"
        "  }\n"
        "  const emptyCjsExports =\n"
        "    requireCommonJsExports &&\n"
        "    typeof mod === 'object' &&\n"
        "    mod !== null &&\n"
        "    Object.keys(mod).length === 0;\n"
        "  function stripNamespacePrefix(rawName) {\n"
        "    for (const ns of expectedNamespaces) {\n"
        "      if (rawName.startsWith(ns + '.')) {\n"
        "        return rawName.slice(ns.length + 1);\n"
        "      }\n"
        "    }\n"
        "    const dotIdx = rawName.indexOf('.');\n"
        "    return dotIdx > 0 ? rawName.slice(dotIdx + 1) : rawName;\n"
        "  }\n"
        "  const missingNs = [];\n"
        "  if (!requireCommonJsExports) {\n"
        "    for (const ns of expectedNamespaces) {\n"
        "      const rootKey = ns.split('.')[0];\n"
        "      const onMod = mod !== null && mod !== undefined && resolveDotted(mod, ns);\n"
        "      const onGlobal = hasNewGlobal(rootKey) && resolveDotted(globalThis, ns);\n"
        "      if (!onMod && !onGlobal) missingNs.push(ns);\n"
        "    }\n"
        "  }\n"
        "  const missingExports = [];\n"
        "  for (const name of expectedExports) {\n"
        "    if (requireCommonJsExports) {\n"
        "      const plainName = stripNamespacePrefix(name);\n"
        "      const onMod =\n"
        "        mod !== null &&\n"
        "        mod !== undefined &&\n"
        "        (resolveDotted(mod, plainName) || resolveDotted(mod, name));\n"
        "      if (!onMod && !missingExports.includes(plainName)) {\n"
        "        missingExports.push(plainName);\n"
        "      }\n"
        "      continue;\n"
        "    }\n"
        "    const rootKey = name.split('.')[0];\n"
        "    const onMod = mod !== null && mod !== undefined && resolveDotted(mod, name);\n"
        "    const onGlobal = hasNewGlobal(rootKey) && resolveDotted(globalThis, name);\n"
        "    let onNs = false;\n"
        "    for (const ns of expectedNamespaces) {\n"
        "      const nsRoot = ns.split('.')[0];\n"
        "      const nsObj = hasNewGlobal(nsRoot) ? getDottedValue(globalThis, ns) : (mod != null ? getDottedValue(mod, ns) : undefined);\n"
        "      if (nsObj !== null && nsObj !== undefined && resolveDotted(nsObj, name)) {\n"
        "        onNs = true;\n"
        "        break;\n"
        "      }\n"
        "    }\n"
        "    if (!onMod && !onGlobal && !onNs) missingExports.push(name);\n"
        "  }\n"
        "  checkDone = true;\n"
        "  if (emptyCjsExports || missingNs.length > 0 || missingExports.length > 0) {\n"
        f"    process.stderr.write({json.dumps(_MISSING_JS_EXPORTS_MARKER)} + JSON.stringify({{ namespaces: missingNs, exports: missingExports, emptyModuleExports: emptyCjsExports }}));\n"
        "    process.exit(3);\n"
        "  }\n"
        "})();\n"
    )


def _build_python_cli_script(target_file: str) -> str:
    rel = target_file.strip("/")
    return (
        "import os, runpy, sys, traceback\n"
        f"_target = {json.dumps(rel)}\n"
        "_abs = os.path.abspath(_target)\n"
        "_dir = os.path.dirname(_abs)\n"
        "_cwd = os.getcwd()\n"
        "sys.path[:] = [_dir] + ([_cwd] if _cwd != _dir else []) + [\n"
        "    p for p in sys.path if p not in ('', _cwd, _dir)\n"
        "]\n"
        "sys.argv = [_target]\n"
        "def _cli_hook(et, ev, tb):\n"
        f"    sys.stderr.write({json.dumps(_UNHANDLED_CLI_CRASH_MARKER + chr(10))})\n"
        "    cur = tb\n"
        "    while cur is not None and cur.tb_frame.f_code.co_filename != _abs:\n"
        "        cur = cur.tb_next\n"
        "    traceback.print_exception(et, ev, cur if cur is not None else tb, file=sys.stderr)\n"
        "sys.excepthook = _cli_hook\n"
        "runpy.run_path(_abs, run_name='__main__')\n"
    )


def _build_js_cli_script(
    target_file: str,
    builtin_destructurings: tuple[tuple[str, tuple[str, ...]], ...] = (),
) -> str:
    rel = target_file.lstrip("./")
    builtin_snippet = _build_js_builtin_destructuring_snippet(
        builtin_destructurings,
        set_check_done=False,
    )
    return (
        "const path = require('node:path');\n"
        "const Module = require('node:module');\n"
        f"const targetFile = path.resolve({json.dumps(rel)});\n"
        "(() => {\n"
        f"{builtin_snippet}"
        "})();\n"
        "process.on('uncaughtException', (err) => {\n"
        f"  process.stderr.write({json.dumps(_UNHANDLED_CLI_CRASH_MARKER + chr(10))} + (err && err.stack ? err.stack : String(err)) + '\\n');\n"
        "  process.exit(1);\n"
        "});\n"
        "process.on('unhandledRejection', (reason) => {\n"
        f"  process.stderr.write({json.dumps(_UNHANDLED_CLI_CRASH_MARKER + chr(10))} + 'UnhandledRejection: ' + (reason && reason.stack ? reason.stack : String(reason)) + '\\n');\n"
        "  process.exit(1);\n"
        "});\n"
        "process.argv = [process.execPath, targetFile];\n"
        "Module.runMain(targetFile);\n"
    )


def _preview_stream(text: str, max_chars: int = 160) -> str:
    single_line = " ".join(text.strip().splitlines())
    if len(single_line) <= max_chars:
        return repr(single_line)
    return repr(single_line[: max_chars - 3] + "...")


def _normalize_candidate_entry(raw_entry: str) -> str:
    cleaned = raw_entry.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/")


def _match_candidate_frame_path(
    raw_frame_path: str,
    sorted_candidates: Sequence[str],
) -> str | None:
    norm = raw_frame_path.strip().replace("\\", "/")
    if norm.startswith("file:///"):
        norm = norm[len("file:///") :]
        if not norm.startswith("/") and not _WIN_DRIVE_RE.match(norm):
            norm = "/" + norm
    elif norm.startswith("file://"):
        norm = norm[len("file://") :]

    if norm.startswith("<sandbox>/"):
        rel = norm[len("<sandbox>/") :].lstrip("./")
        for cand in sorted_candidates:
            if rel == cand:
                return cand
        return None

    stripped = norm
    while stripped.startswith("./"):
        stripped = stripped[2:]
    for cand in sorted_candidates:
        if stripped == cand or norm.endswith("/" + cand):
            return cand
    return None


def _is_python_runtime_internal_frame(raw_frame_path: str) -> bool:
    if raw_frame_path.startswith("<frozen ") or raw_frame_path == "<pytest_shim>":
        return True
    norm_lower = raw_frame_path.replace("\\", "/").lower()
    if "<sandbox>" in norm_lower:
        return False
    if any(
        tok in norm_lower
        for tok in ("/lib/python", "/site-packages/", "/dist-packages/")
    ):
        return True
    if "/lib/" in norm_lower and any(
        tok in norm_lower
        for tok in ("python", "conda", "venv", "appdata/local/programs")
    ):
        return True
    return False


def _parse_node_frame_location(line: str) -> tuple[str, int] | None:
    stripped = line.strip()
    if not stripped.startswith("at "):
        return None
    paren_match = _NODE_AT_PAREN_RE.match(line)
    loc = paren_match.group("loc").strip() if paren_match else None
    if loc is None:
        bare_match = _NODE_AT_BARE_RE.match(line)
        if bare_match is None:
            return None
        loc = bare_match.group("loc").strip()

    if (
        loc in ("<anonymous>", "native")
        or loc.startswith(("node:", "internal/", "[eval]-wrapper:"))
    ):
        return ("__internal__", 0)

    loc_match = _LOC_LINE_COL_RE.match(loc)
    if loc_match is None:
        return None
    path_part = loc_match.group("path").strip()
    if path_part.startswith(("node:", "internal/", "[eval]-wrapper")):
        return ("__internal__", 0)
    return path_part, int(loc_match.group("line"))


def detect_candidate_runtime_crash(
    failure_output: str,
    candidate_files: Sequence[str],
) -> tuple[bool, str | None, str]:
    """Detect unconditional Python/Node language crashes whose innermost frame is in `candidate_files`."""
    if not isinstance(failure_output, str) or not failure_output.strip():
        return False, None, ""
    if isinstance(candidate_files, (str, bytes)) or not isinstance(candidate_files, Sequence):
        return False, None, ""

    normalized_candidates: list[str] = []
    for item in candidate_files:
        if isinstance(item, str):
            norm_c = _normalize_candidate_entry(item)
            if norm_c and norm_c not in normalized_candidates:
                normalized_candidates.append(norm_c)
    if not normalized_candidates:
        return False, None, ""

    sorted_candidates = sorted(normalized_candidates, key=len, reverse=True)
    cleaned = _sanitize_temp_paths(failure_output)
    lines = cleaned.splitlines()

    crash_indices: list[tuple[int, str, str]] = []
    for idx, raw_line in enumerate(lines):
        m = _CRASH_EXCEPTION_LINE_RE.match(raw_line)
        if m is None:
            continue
        etype = m.group("etype")
        emsg = (m.group("emsg") or "").strip()
        if etype == "TypeError" and not _UNCONDITIONAL_TYPEERROR_RE.search(emsg):
            continue
        exc_text = f"{etype}: {emsg}" if emsg else etype
        crash_indices.append((idx, etype, exc_text))

    if not crash_indices:
        if re.search(r"(?:totalCents|remainingCents|actual|:\s*)NaN\b", cleaned):
            return (
                True,
                normalized_candidates[-1],
                f"Numeric NaN corruption detected while testing '{normalized_candidates[-1]}' (check object property names such as item.cents vs item.amount).",
            )
        return False, None, ""

    for exc_idx, etype, exc_text in reversed(crash_indices):
        # 1. Check Python traceback frames preceding exc_idx (outermost -> innermost).
        tb_start = 0
        for back_idx in range(exc_idx - 1, -1, -1):
            if "Traceback (most recent call last):" in lines[back_idx]:
                tb_start = back_idx
                break

        py_project_frames: list[tuple[str | None, int]] = []
        for frame_line in lines[tb_start:exc_idx]:
            pm = _PY_FRAME_LINE_RE.match(frame_line)
            if pm is None:
                continue
            fpath = pm.group("path")
            fline = int(pm.group("line"))
            matched_cand = _match_candidate_frame_path(fpath, sorted_candidates)
            if matched_cand is not None:
                py_project_frames.append((matched_cand, fline))
            elif not _is_python_runtime_internal_frame(fpath):
                py_project_frames.append((None, fline))

        if py_project_frames:
            innermost_cand, innermost_line = py_project_frames[-1]
            if innermost_cand is not None:
                diag = f"Unconditional runtime crash in '{innermost_cand}' (line {innermost_line}): {exc_text}"
                return True, innermost_cand, diag[:320]
            continue

        # 2. Check Node.js stack frames following exc_idx (innermost -> outermost).
        node_project_frames: list[tuple[str | None, int]] = []
        for after_line in lines[exc_idx + 1 :]:
            stripped_after = after_line.strip()
            if not stripped_after:
                if node_project_frames:
                    break
                continue
            parsed_node = _parse_node_frame_location(after_line)
            if parsed_node is None:
                if node_project_frames and not stripped_after.startswith("..."):
                    break
                continue
            npath, nline = parsed_node
            if npath == "__internal__":
                continue
            matched_cand = _match_candidate_frame_path(npath, sorted_candidates)
            node_project_frames.append((matched_cand, nline))

        if node_project_frames:
            innermost_cand, innermost_line = node_project_frames[0]
            if innermost_cand is not None:
                diag = f"Unconditional runtime crash in '{innermost_cand}' (line {innermost_line}): {exc_text}"
                return True, innermost_cand, diag[:320]
            if etype != "SyntaxError":
                continue

        # 3. For Node SyntaxError (or stackless non-TypeError crash), check the `<file>:<line>` header above exc_idx.
        if etype != "TypeError":
            header_cand: tuple[str, int] | None = None
            for hdr_line in lines[max(0, exc_idx - 6) : exc_idx]:
                hdr_stripped = hdr_line.strip()
                if not hdr_stripped or hdr_stripped.startswith(("at ", "File ")):
                    continue
                hm = _LOC_LINE_COL_RE.match(hdr_stripped)
                if hm is None:
                    continue
                hpath = hm.group("path").strip()
                matched_cand = _match_candidate_frame_path(hpath, sorted_candidates)
                if matched_cand is not None:
                    header_cand = (matched_cand, int(hm.group("line")))
                    break
                if hpath in ("[eval]", "<stdin>", "<probe>"):
                    header_cand = None
                    break
            if header_cand is not None:
                diag = f"Unconditional runtime crash in '{header_cand[0]}' (line {header_cand[1]}): {exc_text}"
                return True, header_cand[0], diag[:320]

    return False, None, ""


def _contains_unhandled_crash_output(text: str) -> bool:
    if not text:
        return False
    if _UNHANDLED_CLI_CRASH_MARKER in text:
        return True
    return any(pattern.search(text) for pattern in _TRACEBACK_CRASH_PATTERNS)


def summarize_probe_failure(result: SandboxProbeResult) -> str:
    """Produce a temp-path-sanitized diagnostic summary (`<= 500` chars) for a failed probe."""
    if result.passed and not result.timed_out and result.error is None:
        return ""

    stderr_clean = _sanitize_temp_paths(result.stderr or "")
    stdout_clean = _sanitize_temp_paths(result.stdout or "")
    error_clean = _sanitize_temp_paths(result.error or "")

    for marker in (_IMPORT_ERROR_MARKER, _UNHANDLED_CLI_CRASH_MARKER):
        stderr_clean = stderr_clean.replace(marker + "\n", "").replace(marker, "")

    filtered_lines: list[str] = []
    for line in stderr_clean.splitlines():
        if _NODE_INTERNAL_FRAME_RE.match(line) or _NODE_VERSION_FOOTER_RE.match(line):
            continue
        filtered_lines.append(line)
    stderr_compact = "\n".join(filtered_lines).strip()

    parts: list[str] = []
    if result.timed_out:
        parts.append("Execution timed out in sandbox.")
    if error_clean:
        parts.append(f"Sandbox error: {error_clean.strip()}")
    if stderr_compact:
        parts.append(stderr_compact)
    elif stdout_clean.strip():
        parts.append(f"stdout: {stdout_clean.strip()}")
    elif not parts:
        parts.append(f"Process exited with return code {result.returncode}.")

    combined = "\n".join(parts).strip()
    if len(combined) <= MAX_FAILURE_SUMMARY_CHARS:
        return combined
    marker = "\n...\n"
    head = (MAX_FAILURE_SUMMARY_CHARS - len(marker)) // 2
    tail = MAX_FAILURE_SUMMARY_CHARS - len(marker) - head
    return combined[:head] + marker + combined[-tail:]


_PROBE_ONLY_FRAME_PATHS = frozenset(
    {"<probe>", "<stdin>", "<string>", "[eval]", "[stdin]"}
)
_ANY_EXCEPTION_HEAD_RE = re.compile(
    r"^\s*(?:Uncaught\s+|UnhandledRejection:\s*)?"
    r"(?P<etype>[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception))"
    r"(?:\s*\[[^\]]+\])?(?::\s*(?P<emsg>.*))?$"
)
_MISSING_MODULE_NAME_RE = re.compile(r"""No module named ['"]([^'"]+)['"]""")


def is_probe_self_error(
    result: SandboxProbeResult,
    candidate_files: Sequence[str],
) -> bool:
    """Return True when a probe failed solely due to a probe-author script bug with zero candidate frames."""
    if not isinstance(result, SandboxProbeResult):
        return False
    if result.passed or result.timed_out or result.error is not None:
        return False
    if isinstance(candidate_files, (str, bytes)) or not isinstance(candidate_files, Sequence):
        return False

    normalized_candidates: list[str] = []
    candidate_module_names: set[str] = set()
    for item in candidate_files:
        if isinstance(item, str):
            norm_c = _normalize_candidate_entry(item)
            if norm_c:
                if norm_c not in normalized_candidates:
                    normalized_candidates.append(norm_c)
                posix = PurePosixPath(norm_c)
                stem = posix.stem
                if stem:
                    candidate_module_names.add(stem.casefold())
                dotted = ".".join((*posix.parts[:-1], stem)) if stem else ""
                if dotted:
                    candidate_module_names.add(dotted.casefold())
                if len(posix.parts) > 1 and posix.parts[0]:
                    candidate_module_names.add(posix.parts[0].casefold())

    sorted_candidates = sorted(normalized_candidates, key=len, reverse=True)
    raw_output = "\n".join(p for p in (result.stderr, result.stdout) if p)
    if not raw_output.strip():
        return False

    cleaned = _sanitize_temp_paths(raw_output)
    lines = cleaned.splitlines()
    probe_frame_count = 0
    last_exc: tuple[str, str] | None = None

    for raw_line in lines:
        pm = _PY_FRAME_LINE_RE.match(raw_line)
        if pm is not None:
            fpath = pm.group("path").strip()
            if _match_candidate_frame_path(fpath, sorted_candidates) is not None:
                return False
            if _is_python_runtime_internal_frame(fpath):
                continue
            if fpath in _PROBE_ONLY_FRAME_PATHS:
                probe_frame_count += 1
                continue
            return False

        parsed_node = _parse_node_frame_location(raw_line)
        if parsed_node is not None:
            npath, _ = parsed_node
            if npath == "__internal__":
                continue
            if _match_candidate_frame_path(npath, sorted_candidates) is not None:
                return False
            if npath in _PROBE_ONLY_FRAME_PATHS:
                probe_frame_count += 1
                continue
            return False

        stripped = raw_line.strip()
        if stripped and not stripped.startswith(("at ", "File ")):
            hm = _LOC_LINE_COL_RE.match(stripped)
            if hm is not None:
                hpath = hm.group("path").strip()
                if hpath in _PROBE_ONLY_FRAME_PATHS:
                    probe_frame_count += 1
                    continue
                if (
                    _match_candidate_frame_path(hpath, sorted_candidates) is not None
                    or hpath.startswith("<sandbox>/")
                    or hpath.lower().endswith((".js", ".cjs", ".mjs", ".py"))
                ):
                    return False

        em = _ANY_EXCEPTION_HEAD_RE.match(raw_line)
        if em is not None:
            last_exc = (em.group("etype"), (em.group("emsg") or "").strip())

    if probe_frame_count == 0 or last_exc is None:
        return False

    etype, emsg = last_exc
    if etype not in {
        "SyntaxError",
        "IndentationError",
        "NameError",
        "ModuleNotFoundError",
        "ReferenceError",
    }:
        return False

    if etype == "ModuleNotFoundError":
        mod_match = _MISSING_MODULE_NAME_RE.search(emsg)
        if mod_match is None:
            return False
        missing_mod = mod_match.group(1).strip().casefold()
        missing_root = missing_mod.split(".", 1)[0]
        if missing_mod in candidate_module_names or missing_root in candidate_module_names:
            return False

    return True


def _execute_backend(
    backend: SandboxExecutor,
    files: Mapping[str, bytes],
    language: Literal["python", "javascript"],
    script: str,
    timeout_sec: float | None,
    *,
    inject_pytest_shim: bool = False,
) -> SandboxProbeResult:
    if timeout_sec is not None and timeout_sec <= 0:
        return SandboxProbeResult(
            passed=False,
            returncode=-1,
            stdout="",
            stderr="",
            timed_out=True,
            error=None,
        )
    if isinstance(backend, LocalSubprocessSandboxExecutor):
        if timeout_sec is None:
            return backend.execute(
                files,
                language,
                script,
                inject_pytest_shim=inject_pytest_shim,
            )
        return backend.execute(
            files,
            language,
            script,
            timeout_sec=timeout_sec,
            inject_pytest_shim=inject_pytest_shim,
        )
    if timeout_sec is None:
        return backend.execute(files, language, script)
    if isinstance(backend, DockerSandboxExecutor):
        return backend.execute(files, language, script, timeout_sec=timeout_sec)
    try:
        return backend.execute(files, language, script, timeout_sec=timeout_sec)  # type: ignore[call-arg]
    except TypeError:
        return backend.execute(files, language, script)


def run_sandbox_probe(
    files: Mapping[str, bytes],
    language: Literal["python", "javascript"],
    probe_code: str,
    *,
    executor: SandboxExecutor | None = None,
    timeout_sec: float | None = None,
) -> SandboxProbeResult:
    """Execute an adversarial Python or Node.js probe script against `files` in an isolated sandbox."""
    if language not in ("python", "javascript"):
        return SandboxProbeResult(
            passed=False,
            returncode=-1,
            stdout="",
            stderr="",
            timed_out=False,
            error=f"Unsupported language: {language!r}",
        )
    if not isinstance(probe_code, str) or not probe_code.strip():
        return SandboxProbeResult(
            passed=False,
            returncode=-1,
            stdout="",
            stderr="",
            timed_out=False,
            error="Probe code must be a non-empty string.",
        )

    backend = executor if executor is not None else DockerSandboxExecutor()
    effective_code = probe_code
    if language == "python":
        try:
            tree = ast.parse(probe_code)
            test_fns = [
                n.name
                for n in tree.body
                if isinstance(n, ast.FunctionDef)
                and n.name.startswith("test_")
                and len(n.args.args) == 0
                and len(n.args.posonlyargs) == 0
                and not n.args.kwonlyargs
            ]
            has_top_calls = any(
                isinstance(n, ast.Expr) and isinstance(n.value, ast.Call) for n in tree.body
            )
            if test_fns and not has_top_calls:
                calls_tail = "\n".join(f"{fn}()" for fn in test_fns)
                effective_code = f"{probe_code.rstrip()}\n\n{calls_tail}\n"
        except SyntaxError:
            pass
    elif language == "javascript":
        preload_lines: list[str] = []
        for rel_p, raw_b in files.items():
            norm_p = rel_p.replace("\\", "/").lstrip("./")
            if not norm_p.lower().endswith((".js", ".cjs")):
                continue
            txt_p = bytes(raw_b).decode("utf-8", errors="replace")
            if _has_unguarded_browser_dom_usage(txt_p) or "process.argv" in txt_p or "process.exit" in txt_p:
                continue
            if "globalThis." in txt_p or "window." in txt_p:
                preload_lines.append(f"try {{ require('./' + {json.dumps(norm_p)}); }} catch (_) {{}}")
        if preload_lines:
            effective_code = "\n".join(preload_lines) + "\n" + probe_code
    if language == "python":
        if isinstance(backend, LocalSubprocessSandboxExecutor):
            raw = _execute_backend(
                backend,
                files,
                language,
                effective_code,
                timeout_sec,
                inject_pytest_shim=True,
            )
        else:
            raw = _execute_backend(
                backend,
                files,
                language,
                _build_python_probe_script(effective_code),
                timeout_sec,
            )
    else:
        raw = _execute_backend(backend, files, language, effective_code, timeout_sec)
    clean_stdout = _truncate_output(_sanitize_temp_paths(raw.stdout))
    clean_stderr = _truncate_output(_sanitize_temp_paths(raw.stderr))
    clean_error = _sanitize_temp_paths(raw.error) if raw.error is not None else None
    passed = raw.returncode == 0 and not raw.timed_out and clean_error is None
    return SandboxProbeResult(
        passed=passed,
        returncode=raw.returncode,
        stdout=clean_stdout,
        stderr=clean_stderr,
        timed_out=raw.timed_out,
        error=clean_error,
    )


def verify_module_runtime(
    files: Mapping[str, bytes],
    target_file: str,
    cert: ArtifactCertificate,
    *,
    is_cli: bool = False,
    has_browser_dom: bool = False,
    require_commonjs_exports: bool = False,
    executor: SandboxExecutor | None = None,
    timeout_sec: float | None = None,
) -> LayerVerdict:
    """Run Layer 3 sandboxed import-purity, export-surface, or zero-arg CLI verification."""
    if not isinstance(files, Mapping) or target_file not in files:
        return LayerVerdict(
            layer="layer3_sandbox",
            passed=False,
            issues=(f"Target file {target_file!r} is missing from staged files.",),
            target_file=target_file,
        )

    language = _detect_runtime_language(target_file, cert)
    if language is None:
        return LayerVerdict(
            layer="layer3_sandbox",
            passed=True,
            issues=(),
            target_file=target_file,
        )

    source_bytes = files[target_file]
    source_text = source_bytes.decode("utf-8", errors="replace")

    js_builtin_destructurings = (
        _extract_top_level_builtin_destructurings(source_text)
        if language == "javascript"
        else ()
    )

    if language == "javascript" and not is_cli and has_browser_dom and not require_commonjs_exports:
        if _has_unguarded_browser_dom_usage(source_text) and not js_builtin_destructurings:
            return LayerVerdict(
                layer="layer3_sandbox",
                passed=True,
                issues=(),
                target_file=target_file,
            )

    backend = executor if executor is not None else DockerSandboxExecutor()

    if is_cli:
        script = (
            _build_python_cli_script(target_file)
            if language == "python"
            else _build_js_cli_script(
                target_file,
                builtin_destructurings=js_builtin_destructurings,
            )
        )
        result = _execute_backend(backend, files, language, script, timeout_sec)
        issues: list[str] = []

        if result.timed_out:
            issues.append(
                f"CLI {target_file} timed out when invoked with zero arguments."
            )
            return LayerVerdict(
                layer="layer3_sandbox",
                passed=False,
                issues=tuple(issues),
                target_file=target_file,
            )

        if result.error is not None:
            issues.append(
                f"Sandbox execution error while invoking CLI {target_file}: {result.error}"
            )
            return LayerVerdict(
                layer="layer3_sandbox",
                passed=False,
                issues=tuple(issues),
                target_file=target_file,
            )

        if language == "javascript" and _BROKEN_JS_BUILTIN_MARKER in result.stderr:
            _, _, builtin_payload = result.stderr.partition(_BROKEN_JS_BUILTIN_MARKER)
            broken_issues = _format_broken_js_builtin_issues(target_file, builtin_payload)
            if broken_issues:
                return LayerVerdict(
                    layer="layer3_sandbox",
                    passed=False,
                    issues=tuple(broken_issues),
                    target_file=target_file,
                )

        if _contains_unhandled_crash_output(result.stdout):
            diag = summarize_probe_failure(
                SandboxProbeResult(
                    passed=False,
                    returncode=result.returncode or 1,
                    stdout=result.stdout,
                    stderr="",
                )
            )
            issues.append(
                f"CLI {target_file} emitted an unhandled crash traceback on stdout with zero arguments: {diag}"
            )

        if _contains_unhandled_crash_output(result.stderr):
            diag = summarize_probe_failure(
                SandboxProbeResult(
                    passed=False,
                    returncode=result.returncode or 1,
                    stdout="",
                    stderr=result.stderr,
                )
            )
            issues.append(
                f"CLI {target_file} crashed with an unhandled exception on zero arguments: {diag}"
            )

        if result.returncode != 0:
            if result.stdout != "":
                issues.append(
                    f"CLI {target_file} exited with code {result.returncode} on missing arguments "
                    f"but wrote to stdout ({_preview_stream(result.stdout)}); CLI errors must go to stderr only."
                )
            if result.stderr.strip() == "":
                issues.append(
                    f"CLI {target_file} exited with code {result.returncode} on missing arguments "
                    "without writing a diagnostic message to stderr."
                )
        elif result.stdout.strip() == "" and result.stderr.strip() == "":
            issues.append(
                f"CLI {target_file} exited 0 with empty stdout and empty stderr on zero arguments; "
                "invoke the CLI entrypoint at top level and exit non-zero with an error message on "
                "stderr when required arguments are missing."
            )

        return LayerVerdict(
            layer="layer3_sandbox",
            passed=(len(issues) == 0),
            issues=tuple(issues),
            target_file=target_file,
        )

    # Non-CLI Python or pure JavaScript module import-purity & export check.
    preload_js = (
        _collect_browser_preload_js_files(files, target_file)
        if language == "javascript" and has_browser_dom and not require_commonjs_exports
        else ()
    )
    script = (
        _build_python_import_check_script(target_file, cert.exports)
        if language == "python"
        else _build_js_import_check_script(
            target_file,
            cert.exports,
            cert.namespaces,
            preload_files=preload_js,
            builtin_destructurings=js_builtin_destructurings,
            require_commonjs_exports=bool(require_commonjs_exports),
        )
    )
    result = _execute_backend(backend, files, language, script, timeout_sec)
    issues = []

    if result.timed_out:
        issues.append(
            f"Importing {target_file} timed out (possible infinite loop or blocking top-level call)."
        )
        return LayerVerdict(
            layer="layer3_sandbox",
            passed=False,
            issues=tuple(issues),
            target_file=target_file,
        )

    if result.error is not None:
        issues.append(f"Sandbox execution error while importing {target_file}: {result.error}")
        return LayerVerdict(
            layer="layer3_sandbox",
            passed=False,
            issues=tuple(issues),
            target_file=target_file,
        )

    if language == "javascript" and _BROKEN_JS_BUILTIN_MARKER in result.stderr:
        _, _, builtin_payload = result.stderr.partition(_BROKEN_JS_BUILTIN_MARKER)
        broken_issues = _format_broken_js_builtin_issues(target_file, builtin_payload)
        if broken_issues:
            return LayerVerdict(
                layer="layer3_sandbox",
                passed=False,
                issues=tuple(broken_issues),
                target_file=target_file,
            )

    stderr_user = result.stderr
    missing_exports: list[str] = []
    missing_namespaces: list[str] = []
    empty_module_exports = False

    if language == "python" and _MISSING_PY_EXPORTS_MARKER in stderr_user:
        stderr_user, _, payload_str = stderr_user.partition(_MISSING_PY_EXPORTS_MARKER)
        try:
            parsed_missing = json.loads(payload_str.strip())
            if isinstance(parsed_missing, list):
                missing_exports = [str(item) for item in parsed_missing]
        except ValueError:
            missing_exports = list(cert.exports)
    elif language == "javascript" and _MISSING_JS_EXPORTS_MARKER in stderr_user:
        stderr_user, _, payload_str = stderr_user.partition(_MISSING_JS_EXPORTS_MARKER)
        try:
            parsed_js = json.loads(payload_str.strip())
            if isinstance(parsed_js, dict):
                missing_namespaces = [str(item) for item in parsed_js.get("namespaces", ())]
                missing_exports = [str(item) for item in parsed_js.get("exports", ())]
                empty_module_exports = bool(parsed_js.get("emptyModuleExports", False))
        except ValueError:
            missing_exports = list(cert.exports)

    has_missing_marker = bool(missing_exports or missing_namespaces or empty_module_exports)
    if _IMPORT_ERROR_MARKER in result.stderr or (result.returncode != 0 and not has_missing_marker):
        diag = summarize_probe_failure(result)
        issues.append(f"Runtime error while importing {target_file}: {diag}")
        return LayerVerdict(
            layer="layer3_sandbox",
            passed=False,
            issues=tuple(issues),
            target_file=target_file,
        )

    if result.stdout != "":
        issues.append(
            f"Importing {target_file} produced unexpected top-level stdout output: "
            f"{_preview_stream(result.stdout)}"
        )

    if stderr_user != "":
        issues.append(
            f"Importing {target_file} produced unexpected top-level stderr output: "
            f"{_preview_stream(stderr_user)}"
        )

    if empty_module_exports:
        issues.append(
            f"CommonJS module '{target_file}' left module.exports empty "
            "(assign 'module.exports = { ... }' instead of attaching only to globalThis)."
        )

    if missing_namespaces:
        issues.append(
            f"Module {target_file} is missing declared namespaces: {', '.join(missing_namespaces)}"
        )

    if missing_exports:
        issues.append(
            f"Module {target_file} is missing declared exports: {', '.join(missing_exports)}"
        )

    return LayerVerdict(
        layer="layer3_sandbox",
        passed=(len(issues) == 0),
        issues=tuple(issues),
        target_file=target_file,
    )


__all__ = [
    "DEFAULT_SANDBOX_IMAGE",
    "DockerSandboxExecutor",
    "LocalSubprocessSandboxExecutor",
    "SandboxExecutor",
    "SandboxProbeResult",
    "detect_candidate_runtime_crash",
    "is_probe_self_error",
    "run_sandbox_probe",
    "summarize_probe_failure",
    "verify_module_runtime",
]
