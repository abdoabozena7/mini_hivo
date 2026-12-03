"""Single desktop authority: durable Studio state and fenced Mini Hivo v2 execution."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from difflib import unified_diff
from http.client import HTTPException
from html.parser import HTMLParser
from importlib import import_module
from inspect import Parameter, signature
import ast
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from hivo.hybrid.local import _validate_local_model_tag, _validate_local_url
from hivo.hybrid.local_swarm import run_local_swarm
from hivo.hybrid.runner import HybridAgentRunner, HybridRunConfig
from hivo.hybrid.sandbox_verifier import SandboxExecutor
from hivo.providers import EndpointConfig, ModelResponse, ProviderError, TokenUsage, ollama_worker
from hivo.providers.clients import OllamaClient, OpenAICompatClient, normalize_tool_calls
from hivo.tools import ALL_TOOLS, HookRegistry, ToolContext, ToolProfile, create_tool_binding, err_result
from hivo.tools.base import atomic_write_bytes, is_secret_path
from hivo.tools.process_tool import _launch_owned

from .intake_router import IntakeRouter, _INSTALL_COMMAND
from .protocol import (
    APPROVAL_POLICIES, ROUTING_MODES, SLASH_COMMANDS, ApprovalRequestRecord, ChatMessage,
    FileDiffRecord, PlanSnapshot, PlanTaskItem, ProjectMemoryEntry, ServerEventEnvelope,
    SubmitTurnRequest, VerificationCheckRecord, WorkspaceRecord, redact_sensitive_text, sha256_hex,
)


_MAX_FILE = 8 * 1024 * 1024
_SKIP = frozenset({".git", ".scratch", ".venv", ".ssh", ".aws", "node_modules", "__pycache__", ".pytest_cache"})
_WEB = frozenset({".html", ".htm", ".css", ".js", ".mjs"})
_MIME = {
    ".htm": "text/html; charset=utf-8", ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
    ".svg": "image/svg+xml", ".gif": "image/gif", ".ico": "image/x-icon", ".woff": "font/woff", ".woff2": "font/woff2",
}
_PATH_IN_TASK = re.compile(
    r"(?<![\w/\\.:@-])(?:[\w.-]+[/\\])*[\w-][\w.-]*\.(?:html?|css|m?js|py|json|md|txt|svg|toml|ya?ml)(?![\w/\\-])", re.I,
)
_BUILD = re.compile(r"\b(create|build|write|generate|make|edit|update|fix|implement|add|delete|remove|change|setup|refactor)\b|\u0623\u0646\u0634\u0626|\u0627\u0646\u0634\u0626|\u0643\u062a\u0628|\u0639\u062f\u0644", re.I)
_DELETE_REQUEST = re.compile(r"^(?:(?:please|can you)\s+)*(?:delete|remove)\s+.+", re.I)
_PATH_ESCAPE = re.compile(r"(?:^|[\s`\"'])(?:\.\.[/\\]|~[/\\]|[A-Za-z]:[/\\]|[/\\])[^\s]+")
_INSPECT = re.compile(r"^(inspect|read|explain|show|summarize|review|what is in)\b", re.I)
_HELLO = re.compile(r"\bhello[\s,!?-]+world\b", re.I)
_EXPECTED = re.compile(r"\b(?:display(?:s|ing)?|show(?:s|ing)?|render(?:s|ing)?|print(?:s|ing)?|outputs?|says?)\s+[`\"'“]([^`\"'”\r\n]{1,240})[`\"'”]", re.I)
_INTERACTIVE = re.compile(r"\b(click|button|counter|form|interactive|animation|onclick|submit|toggle|calculator|timer)\b", re.I)
_THINK_TAG = re.compile(r"</?think\s*>", re.I)
_TERMINAL = frozenset({"completed", "verified", "already_verified", "failed", "failed_provider", "cancelled"})
_GIT_OUTPUT_LIMIT = 64 * 1024
_GIT_PATCH_HEADER = re.compile(rb"([|\\/_. ]*)diff --(git|cc|combined) (.*)")
_GIT_PATCH_SEPARATOR = re.compile(rb' (?="?b/)')
_GIT_COMMIT_HEADER = re.compile(rb"(?:commit )?[0-9a-f]{4,64}(?: |$)")
_GIT_GRAPH_COMMIT_HEADER = re.compile(rb"[|\\/_. ]*\* (?:commit )?[0-9a-f]{4,64}(?: |$)")
_COMMAND_OUTPUT_LIMIT = 32 * 1024
_OUTPUT_LOOKAHEAD = 4096
_BLOCKED_COMMAND = (
    "Blocked by Mini Hivo single-authority policy: only read-only Git/syntax inspection commands "
    "run in the studio terminal; use a chat turn for journaled workspace edits."
)
_SHELL_OPERATOR = re.compile(r"[&;|<>`\x00\r\n]|\$\(")
_GIT_DIFF_OPTIONS = frozenset({
    "--no-color", "--color=never", "--no-ext-diff", "--no-textconv", "--no-renames", "-p", "--patch", "--no-patch",
    "--stat", "--shortstat", "--numstat", "--name-only", "--name-status", "--summary",
})
_GIT_HISTORY_OPTIONS = _GIT_DIFF_OPTIONS | {
    "--oneline", "--decorate", "--decorate=short", "--decorate=full", "--no-decorate", "--no-show-signature",
}
_GIT_INSPECTION_OPTIONS = {
    "status": frozenset({"-s", "-b", "--short", "--branch", "--long", "--porcelain", "--porcelain=v1", "--porcelain=v2",
                         "-u", "-uno", "-unormal", "-uall", "--untracked-files", "--untracked-files=no",
                         "--untracked-files=normal", "--untracked-files=all", "--ignored", "--no-renames"}),
    "diff": _GIT_DIFF_OPTIONS | {"--cached", "--staged", "--check", "--exit-code", "--quiet"},
    "log": _GIT_HISTORY_OPTIONS | {"--all", "--graph", "--first-parent", "--reverse", "--no-merges", "--merges"},
    "show": _GIT_HISTORY_OPTIONS,
    "branch": frozenset({"--show-current", "--list", "-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose", "--no-color"}),
}
# py_compile always writes bytecode, even with -B. Compile into memory in an isolated interpreter instead.
_COMPILE_ONLY = r"""
from pathlib import Path
import os
import stat
import sys

root = Path.cwd()
limit = int(sys.argv[1])
failed = False
for name in sys.argv[2:]:
    path = root / name
    try:
        info = path.lstat()
        if path.resolve() != path or not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError('not an accessible, bounded regular file')
        with path.open('rb') as stream:
            opened = os.fstat(stream.fileno())
            if not os.path.samestat(info, opened) or not stat.S_ISREG(opened.st_mode):
                raise ValueError('file changed while opening')
            source = stream.read(limit + 1)
        if len(source) > limit:
            raise ValueError('file exceeds the syntax check size limit')
        compile(source, name, 'exec', dont_inherit=True)
    except SyntaxError as exc:
        print(f'{name}:{exc.lineno or 0}: {exc.msg}', file=sys.stderr)
        failed = True
    except (OSError, ValueError, RuntimeError) as exc:
        print(f'{name}: {exc}', file=sys.stderr)
        failed = True
sys.exit(int(failed))
"""
_EMBEDDING_MODEL = re.compile(
    r"(?:^|[-_])(?:embed(?:ding(?:gemma|s)?)?|bge|e5|all-minilm)(?:$|[-_0-9])", re.I,
)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS studio_workspaces (
  workspace_id TEXT PRIMARY KEY, path TEXT NOT NULL, path_key TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
  created_at TEXT NOT NULL, last_opened_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS studio_sessions (
  session_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES studio_workspaces,
  title TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, seq INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS studio_runs (
  run_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES studio_sessions,
  client_message_id TEXT NOT NULL, request TEXT NOT NULL, state TEXT NOT NULL, UNIQUE(session_id, client_message_id)
);
CREATE TABLE IF NOT EXISTS studio_messages (
  message_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES studio_sessions, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS studio_events (
  session_id TEXT NOT NULL REFERENCES studio_sessions, seq INTEGER NOT NULL, body TEXT NOT NULL,
  PRIMARY KEY(session_id, seq)
);
CREATE TABLE IF NOT EXISTS studio_settings (name TEXT PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS studio_checkpoints (
  checkpoint_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES studio_sessions,
  run_id TEXT NOT NULL REFERENCES studio_runs, label TEXT NOT NULL, created_at TEXT NOT NULL, restored_at TEXT
);
CREATE TABLE IF NOT EXISTS studio_mutations (
  ordinal INTEGER PRIMARY KEY, checkpoint_id TEXT NOT NULL REFERENCES studio_checkpoints,
  path TEXT NOT NULL, before_bytes BLOB, after_sha TEXT, phase TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS studio_sessions_workspace ON studio_sessions(workspace_id, updated_at);
CREATE INDEX IF NOT EXISTS studio_runs_session ON studio_runs(session_id);
CREATE INDEX IF NOT EXISTS studio_messages_session ON studio_messages(session_id);
CREATE INDEX IF NOT EXISTS studio_checkpoints_session ON studio_checkpoints(session_id);
CREATE INDEX IF NOT EXISTS studio_mutations_checkpoint ON studio_mutations(checkpoint_id);
"""


class ServiceError(RuntimeError):
    def __init__(self, status: int, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code or {
            400: "invalid_request", 401: "unauthorized", 403: "forbidden", 404: "not_found", 409: "conflict",
            413: "too_large", 429: "rate_limited", 503: "unavailable",
        }.get(status, "service_error")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True)


def _id(kind: str) -> str:
    return f"{kind}_{uuid4().hex}"


def _module(name: str) -> Any:
    try:
        return import_module(f".{name}", __package__)
    except ModuleNotFoundError as exc:
        if exc.name != f"{__package__}.{name}":
            raise
        return None


def _hash(data: bytes | None) -> str | None:
    return sha256_hex(data) if data is not None else None


def _text(value: object, label: str, *, limit: int = 32_000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
        raise ServiceError(400, f"{label} must be a non-empty string of at most {limit} characters.")
    value.encode("utf-8")
    return value.strip()


def _path(root: Path, raw: str, *, allow_root: bool = False) -> Path:
    if allow_root and raw in {"", "."}:
        return root
    if not isinstance(raw, str) or not raw or len(raw) > 1024 or PureWindowsPath(raw).anchor:
        raise ServiceError(403, "Use a workspace-relative file path.")
    parts = raw.replace("\\", "/").split("/")
    if any(
        not part or part in {".", ".."} or part.casefold() in _SKIP
        or any(ord(char) < 32 or char in '<>:"|?*' for char in part)
        or getattr(ntpath, "isreserved", lambda p: p.endswith((".", " ")) or PureWindowsPath(p).is_reserved())(part)
        for part in parts
    ) or is_secret_path("/".join(parts)):
        raise ServiceError(403, "The path is outside the accessible workspace file scope.")
    candidate = root.joinpath(*parts)
    try:
        resolved = candidate.resolve()
        if resolved != candidate:
            raise ServiceError(403, "Linked workspace paths are not allowed.")
    except (OSError, RuntimeError) as exc:
        if isinstance(exc, ServiceError):
            raise
        raise ServiceError(403, "The workspace path cannot be resolved safely.") from None
    return resolved


def _read(path: Path) -> bytes | None:
    def stamp(info: os.stat_result) -> tuple:
        return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or path.resolve() != path:
        raise ServiceError(403, "Only regular workspace files can be accessed.")
    if info.st_size > _MAX_FILE:
        raise ServiceError(413, "Workspace file is too large.")
    with path.open("rb") as stream:
        if stamp(os.fstat(stream.fileno()))[:-1] != stamp(info)[:-1]:
            raise ServiceError(409, "The file changed while being opened.")
        data = stream.read(_MAX_FILE + 1)
    if len(data) > _MAX_FILE or path.resolve() != path or stamp(path.lstat()) != stamp(info):
        raise ServiceError(409, "The file changed while being read.")
    return data


def _inspection_env(root: Path) -> dict[str, str]:
    env = {name: os.environ[name] for name in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE") if name in os.environ}
    folders = [Path(folder.strip('"')) for folder in os.get_exec_path()]
    env["PATH"] = os.pathsep.join(str(folder) for folder in folders if folder.is_absolute() and not folder.is_relative_to(root))
    return env


def _inspection_executable(name: str, root: Path, env: dict[str, str]) -> str:
    binary = name + (".exe" if os.name == "nt" else "")
    for folder in os.get_exec_path(env):
        candidate = Path(folder) / binary
        if candidate.is_absolute() and candidate.is_file() and os.access(candidate, os.X_OK):
            resolved = candidate.resolve(strict=True)
            if not resolved.is_relative_to(root):
                return str(resolved)
    raise FileNotFoundError(f"{name} is unavailable.")


def _capture_inspection(argv: list[str], root: Path, env: dict[str, str], deadline: float,
                        limit: int) -> subprocess.CompletedProcess[bytes]:
    timeout = max(0.0, deadline - time.monotonic())
    if not timeout:
        raise subprocess.TimeoutExpired(argv, timeout)
    owned = _launch_owned(argv, root, env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, executable=argv[0])
    stdout, stderr = bytearray(), bytearray()
    cap = limit + _OUTPUT_LOOKAHEAD
    failed = threading.Event()

    def drain(pipe, output: bytearray) -> None:
        try:
            with pipe:
                while chunk := pipe.read1(8192):
                    if len(output) < cap:
                        output.extend(chunk[:cap - len(output)])
        except OSError:
            failed.set()

    streams = ((owned.process.stdout, stdout), (owned.process.stderr, stderr))
    readers: list[threading.Thread] = []
    expired = False
    try:
        for pipe, output in streams:
            reader = threading.Thread(target=drain, args=(pipe, output), daemon=True)
            reader.start()
            readers.append(reader)
        while not owned.launcher_exited():
            if (remaining := deadline - time.monotonic()) <= 0:
                expired = True
                break
            time.sleep(min(0.01, remaining))
    finally:
        try:
            code = owned.finish()
        finally:
            for reader in readers:
                reader.join(0.5)
            for pipe, _ in streams[len(readers):]:
                pipe.close()
    if expired:
        raise subprocess.TimeoutExpired(argv, timeout, output=bytes(stdout), stderr=bytes(stderr))
    if failed.is_set() or any(reader.is_alive() for reader in readers):
        raise OSError("Could not capture the inspection command output.")
    return subprocess.CompletedProcess(argv, code, bytes(stdout), bytes(stderr))


class _WorkspaceGit:
    def __init__(self, root: Path, deadline: float) -> None:
        self.root, self.deadline = root, deadline
        self.env = _inspection_env(root)
        self.executable = _inspection_executable("git", root, self.env)
        self.env.update(
            GIT_CEILING_DIRECTORIES=str(root.parent), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
            GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1",
            GIT_ALLOW_PROTOCOL="", GIT_ATTR_NOSYSTEM="1", LC_ALL="C",
        )
        self.options = ["--no-pager", "--literal-pathspecs", "-c", "core.fsmonitor=false", "-c", "color.ui=never",
                        "-c", "core.quotePath=false", "-c", "submodule.recurse=false", "-c", "diff.submodule=short",
                        "-c", "log.showSignature=false", "-c", f"core.attributesFile={os.devnull}"]

    def prepare(self) -> bool:
        metadata = self.root / ".git"
        if metadata.resolve() != metadata:
            return False
        probe = self.run("rev-parse", "--is-inside-work-tree", limit=4096)
        if not metadata.exists() or b"not a git repository" in probe.stderr:
            return False
        if probe.returncode:
            raise OSError("Git could not inspect the registered workspace.")
        if probe.stdout.strip() != b"true":
            return False
        self.env["GIT_WORK_TREE"] = str(self.root)
        # Clean/process filters can run even on status and diff. Disable every configured driver before inspecting.
        filters = self.run("config", "--includes", "--null", "--name-only", "--get-regexp",
                           r"^filter\..*\.(clean|process|required)$", limit=8192)
        if filters.returncode not in {0, 1} or len(filters.stdout) > 8192:
            raise OSError("Git inspection could not verify the repository filter configuration.")
        for raw in dict.fromkeys(filters.stdout.split(b"\0")[:-1]):
            key = raw.decode("utf-8", errors="strict")
            if not re.fullmatch(r"filter\.[^=\x00-\x1f]+\.(?:clean|process|required)", key):
                raise OSError("Git inspection encountered an unsupported filter configuration.")
            self.options.extend(("-c", f"{key}={'false' if key.endswith('.required') else ''}"))
        return True

    def run(self, action: str, *args: str, limit: int = _GIT_OUTPUT_LIMIT) -> subprocess.CompletedProcess[bytes]:
        options: tuple[str, ...] = ()
        if action in {"diff", "log", "show"}:
            options = ("--no-ext-diff", "--no-textconv", "--ignore-submodules=all", "--no-color",
                       "--src-prefix=a/", "--dst-prefix=b/")
        elif action == "status":
            options = ("--ignore-submodules=all",)
        argv = [self.executable, *self.options, action, *options, *args]
        return _capture_inspection(argv, self.root, self.env, self.deadline, limit)


def _workspace_git(root: Path, deadline: float) -> _WorkspaceGit | None:
    try:
        git = _WorkspaceGit(root, deadline)
    except FileNotFoundError:
        return None
    return git if git.prepare() else None


def _status_path(path: str) -> str:
    return json.dumps(path, ensure_ascii=False) if any(ord(ch) < 32 for ch in path) else path


def _git_path_allowed(root: Path, path: bytes) -> bool:
    try:
        _path(root, path.decode("utf-8"))
    except (ServiceError, UnicodeError):
        return False
    return True


def _git_patch_path(token: bytes, prefix: bytes = b"") -> bytes | None:
    if token.startswith(b'"'):
        try:
            token = ast.literal_eval("b" + token.decode("ascii"))
        except (ValueError, SyntaxError):
            return None
    if not isinstance(token, bytes) or not token.startswith(prefix):
        return None
    return token[len(prefix):]


def _git_patch_paths_allowed(root: Path, kind: bytes, fields: bytes) -> bool:
    if kind != b"git":
        path = _git_patch_path(fields)
        return path is not None and _git_path_allowed(root, path)
    # Ordinary spaces are not quoted by Git. Reject an ambiguous split if any candidate is protected.
    found = False
    for split in _GIT_PATCH_SEPARATOR.finditer(fields):
        before = _git_patch_path(fields[:split.start()], b"a/")
        after = _git_patch_path(fields[split.end():], b"b/")
        if before is not None and after is not None:
            found = True
            if not _git_path_allowed(root, before) or not _git_path_allowed(root, after):
                return False
    return found


def _public_git_patch(root: Path, raw: bytes, *, graph: bool) -> bytes:
    output = bytearray()
    prefix = None
    keep = True
    commit_header = _GIT_GRAPH_COMMIT_HEADER if graph else _GIT_COMMIT_HEADER
    lines = raw.split(b"\n")
    for i, line in enumerate(lines):
        complete = i < len(lines) - 1
        # A graph-prefixed context line can itself start with "diff --git"; it is still part of the current block.
        in_hunk = (prefix is not None and line.startswith(prefix)
                   and line[len(prefix):len(prefix) + 1] in (b" ", b"+", b"-", b"\\"))
        if not in_hunk:
            header = _GIT_PATCH_HEADER.fullmatch(line)
            if header and (graph or not header[1]):
                prefix = header[1]
                keep = complete and _git_patch_paths_allowed(root, header[2], header[3])
            elif commit_header.match(line):
                prefix, keep = None, True
        if keep:
            output.extend(line)
            if complete:
                output.extend(b"\n")
    return bytes(output)


def _command_path(root: Path, arg: str, *, allow_root: bool = True) -> str:
    if not arg:
        raise ValueError("A workspace-relative path is required.")
    normalized = arg.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    path = _path(root, normalized or ".", allow_root=allow_root)
    return path.relative_to(root).as_posix()


def _git_command_args(root: Path, args: list[str]) -> list[str]:
    if args[:1] == ["--no-pager"]:
        args = args[1:]
    if not args or args[0] not in _GIT_INSPECTION_OPTIONS:
        raise ValueError("Not an inspection subcommand.")
    action, *tail = args
    result, paths_only = [action], False
    remaining = iter(tail)
    for arg in remaining:
        if paths_only:
            result.append(_command_path(root, arg))
        elif arg == "--" and action != "branch":
            paths_only = True
            result.append(arg)
        elif arg in _GIT_INSPECTION_OPTIONS[action]:
            result.append(arg)
        elif action in {"log", "show"} and arg in {"-n", "--max-count"}:
            count = next(remaining, "")
            if not re.fullmatch(r"[0-9]{1,6}", count):
                raise ValueError("Invalid revision count.")
            result += [arg, count]
        elif action in {"log", "show"} and re.fullmatch(r"(?:-n?|--max-count=)[0-9]{1,6}", arg):
            result.append(arg)
        elif action == "diff" and re.fullmatch(r"(?:-U|--unified=)[0-9]{1,4}", arg):
            result.append(arg)
        elif arg.startswith("-"):
            raise ValueError("Unexpected Git option.")
        elif action == "branch":
            # Without an explicit listing mode a positional branch name creates a new ref.
            if "--list" not in result or not re.fullmatch(r"[\w./*?\[\]-]+", arg):
                raise ValueError("Branches can only be listed.")
            result.append(arg)
        else:
            _command_path(root, arg)
            result.append(arg.replace("\\", "/"))
    return result


def _unittest_args(root: Path, args: list[str]) -> list[str]:
    discover = args[:1] == ["discover"]
    result = ["discover"] if discover else []
    args_iter = iter(args[1:] if discover else args)
    for arg in args_iter:
        if arg in {"-v", "--verbose", "-q", "--quiet", "-f", "--failfast", "-b", "--buffer"}:
            result.append(arg)
        elif discover and arg in {"-s", "--start-directory", "-t", "--top-level-directory"}:
            result += [arg, _command_path(root, next(args_iter, ""))]
        elif discover and arg in {"-p", "--pattern"}:
            pattern = next(args_iter, "")
            if not re.fullmatch(r"[\w.*?\[\]-]+", pattern):
                raise ValueError("Use a file name pattern without a directory.")
            result += [arg, pattern]
        elif arg.startswith("-") or not arg:
            raise ValueError("Unexpected unittest option.")
        elif discover or re.search(r"[/\\]|\.py$", arg):
            result.append(_command_path(root, arg, allow_root=discover))
        elif re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", arg):
            result.append(arg)
        else:
            raise ValueError("Use a workspace-relative file or unittest name.")
    return result


def _targets(message: str) -> tuple[str, ...]:
    names = tuple(dict.fromkeys(match[0].replace("\\", "/") for match in _PATH_IN_TASK.finditer(message)))
    if names:
        return names
    if re.search(r"\b(html|website|web page|webpage)\b", message, re.I):
        if re.search(r"\b(css|javascript|js)\b", message, re.I):
            return ("index.html",) + (("styles.css",) if re.search(r"\bcss\b", message, re.I) else ()) + (
                ("script.js",) if re.search(r"\b(javascript|js)\b", message, re.I) else ()
            )
        return ("hello.html" if _HELLO.search(message) else "index.html",)
    if re.search(r"\bpython\b", message, re.I):
        return ("hello.py" if _HELLO.search(message) else "main.py",)
    return ()


def _routing(request: SubmitTurnRequest) -> str:
    if request.mode != "auto":
        return request.mode
    if _INSPECT.search(request.message) and not _BUILD.search(request.message):
        return "inspect"
    return "hybrid" if _BUILD.search(request.message) else "chat"


def _install_request(message: str) -> str | None:
    text = re.sub(r"^(?:(?:please|(?:can|could|would) you)\s+)+", "", message, flags=re.I)
    launch = re.match(r"(?:run|execute)\s+", text, re.I)
    if launch is None and _BUILD.match(text):
        launch = re.search(r"\b(?:by|and|then)\s+(?:run(?:ning)?|execut(?:e|ing))\s+", text, re.I)
    candidate = text[launch.end():] if launch else text
    if candidate and candidate[0] in "`\"'":
        candidate, closed, _ = candidate[1:].partition(candidate[0])
        if not closed:
            return None
    if _INSTALL_COMMAND.match(candidate):
        return candidate.rstrip()
    return "" if re.match(r"install\s+\S", text, re.I) else None


def _expected_text(message: str) -> tuple[str | None, bool]:
    if match := _EXPECTED.search(message):
        return match[1], True
    return ("Hello World", False) if _HELLO.search(message) else (None, False)


def _matches_text(actual: str, expected: str, literal: bool) -> bool:
    if literal:
        return " ".join(expected.split()) in " ".join(actual.split())
    return bool(_HELLO.search(actual))


class _StaticHTML(HTMLParser):
    _INVISIBLE = frozenset({"head", "title", "script", "style", "template", "noscript"})
    _VOID = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, bool]] = []
        self.visible: list[str] = []
        self.dependencies: set[str] = set()
        self.active = False
        self.markup = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        self.markup |= tag in {"html", "body", "main", "h1", "h2", "h3", "div", "p", "span", "section", "header", "article"}
        style = (values.get("style") or "").lower().replace(" ", "")
        hidden = (
            tag in self._INVISIBLE or "hidden" in values or "inert" in values
            or "display:none" in style or "visibility:hidden" in style or "opacity:0" in style
            or (self.stack and self.stack[-1][1])
        )
        if tag not in self._VOID:
            self.stack.append((tag, bool(hidden)))
        if tag in {"script", "style", "iframe", "base", "object", "embed"} or (
            tag == "link" and "stylesheet" in (values.get("rel") or "").lower().split()
        ):
            self.active = True
            ref = values.get("src" if tag == "script" else "href")
            if ref and tag in {"link", "script"}:
                self.dependencies.add(ref)
        if tag in {"div", "p", "br", "li", "section", "h1", "h2", "h3"} and not hidden:
            self.visible.append(" ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break

    def handle_data(self, data: str) -> None:
        if not self.stack or not self.stack[-1][1]:
            self.visible.append(data)


def _check(kind: str, status: str, summary: str, paths: tuple[str, ...], details: Any = None) -> VerificationCheckRecord:
    return VerificationCheckRecord(_id("check"), kind, kind.replace("_", " ").title(), status, summary, details, paths)


class _StaticWebVerifier:
    """Independent, deliberately narrow fallback for visible text in static HTML."""

    def verify(self, root: Path, paths: tuple[str, ...], message: str) -> VerificationCheckRecord:
        expected, literal = _expected_text(message)
        html_paths = tuple(p for p in paths if Path(p).suffix.lower() in {".html", ".htm"})
        if not html_paths or expected is None:
            return _check("web_behavior", "verification_unavailable", "No independent web behavior was specified.", paths)
        dynamic = bool(_INTERACTIVE.search(message))
        dependencies: set[str] = set()
        for rel in html_paths:
            data = _read(_path(root, rel))
            if not data:
                return _check("web_behavior", "verified_failed", "A required HTML entry is missing or empty.", paths)
            parser = _StaticHTML()
            try:
                parser.feed(data.decode("utf-8-sig"))
                parser.close()
            except (UnicodeError, ValueError):
                return _check("web_behavior", "verified_failed", "The HTML entry is not readable UTF-8.", paths)
            if not parser.markup:
                return _check("web_behavior", "verified_failed", "The entry does not contain recognizable HTML markup.", paths)
            dynamic |= parser.active
            for ref in parser.dependencies:
                url = urlsplit(ref)
                if url.scheme or url.netloc or url.path.startswith("/"):
                    return _check("web_behavior", "verification_unavailable", "An external resource cannot be verified offline.", paths)
                local = (Path(rel).parent / unquote(url.path)).as_posix()
                if not _read(_path(root, local)):
                    return _check("web_behavior", "verified_failed", "A linked stylesheet or script is missing or empty.", paths)
                dependencies.add(local)
            if not _matches_text("".join(parser.visible), expected, literal) and not parser.active:
                return _check("web_behavior", "verified_failed", "The requested text is not visible in the HTML body.", paths)
        if any(Path(p).suffix.lower() in _WEB and p not in html_paths and p not in dependencies for p in paths):
            return _check("web_behavior", "verified_failed", "A required web asset is not linked by the HTML.", paths)
        if dynamic:
            return _check("web_behavior", "verification_unavailable", "Interactive or styled behavior needs a browser oracle.", paths)
        return _check("web_behavior", "verified_passed", "Observed the requested visible text in static HTML.", paths)


class _DockerExecutor:
    def __init__(self, sandbox: Any) -> None:
        self.sandbox = sandbox

    def run(self, command: list[str], *, cwd: str, timeout: float, env: dict, stdin: str | None) -> Any:
        image_kw = {"image": os.environ["HIVO_DOCKER_SANDBOX_IMAGE"]} if os.environ.get("HIVO_DOCKER_SANDBOX_IMAGE") else {}
        return self.sandbox.run_in_container(
            Path(cwd), list(command), timeout_sec=timeout,
            stdin_bytes=stdin.encode("utf-8") if stdin is not None else None, **image_kw,
        )


class _DockerPythonVerifier:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def verify(self, root: Path, paths: tuple[str, ...], message: str, *,
               preimages: Mapping[str, bytes | None] | None = None) -> VerificationCheckRecord | list[VerificationCheckRecord]:
        scripts = tuple(p for p in paths if p.endswith(".py"))
        expected, literal = _expected_text(message)
        for rel in scripts:
            data = _read(_path(root, rel))
            if not data:
                return _check("python_behavior", "verified_failed", "A required Python file is missing or empty.", paths)
            try:
                ast.parse(data)
            except (SyntaxError, ValueError):
                return _check("python_behavior", "verified_failed", "A required Python file has invalid syntax.", paths)
        adapter = _module("docker_sandbox")
        sandbox = getattr(adapter, "IsolatedDockerSandbox", None)
        if sandbox is None:
            return _check("python_behavior", "verification_unavailable", "The isolated Docker sandbox is unavailable.", paths)
        container = sandbox(staging_root=self.directory / "container")
        cli = _module("python_verifier")
        structured_cli = bool(
            re.search(
                r"--json\b|\b(?:corrupt|malformed|invalid\s+input|non-?integer|missing\s+(?:file|arg\w*)|command-?line\s+arg\w*)\b",
                message,
                re.I,
            )
        )
        if structured_cli and getattr(cli, "PythonBehavioralVerifier", None) is not None:
            if not container.probe_docker_status().available:
                return _check("python_behavior", "verification_unavailable", "The isolated Docker sandbox is unavailable.", paths)
            baseline = None
            try:
                if preimages and any(value is not None for value in preimages.values()):
                    baseline = adapter.stage_workspace_copy(root, self.directory / "baseline")
                    for rel, previous in preimages.items():
                        target = _path(baseline, rel)
                        if previous is None:
                            target.unlink(missing_ok=True)
                        else:
                            atomic_write_bytes(target, previous)
                spec = cli.derive_python_spec_from_prompt(message, paths, baseline or root)
                verifier = cli.PythonBehavioralVerifier(executor=_DockerExecutor(container), container_python="python3")
                return verifier.verify_python_project(root, spec, baseline_root=baseline)
            finally:
                if baseline is not None:
                    shutil.rmtree(baseline.parent, ignore_errors=True)
        if len(scripts) != 1 or expected is None:
            return _check("python_behavior", "verification_unavailable", "No independent Python behavior was specified.", paths)
        image_kw = {"image": os.environ["HIVO_DOCKER_SANDBOX_IMAGE"]} if os.environ.get("HIVO_DOCKER_SANDBOX_IMAGE") else {}
        result = container.run_in_container(root, ["python3", "-I", "-B", f"./{scripts[0]}"], timeout_sec=15, **image_kw)
        if not result.available:
            return _check("python_behavior", "verification_unavailable", "The isolated Docker sandbox is unavailable.", paths)
        if result.timed_out or result.exit_code != 0 or not _matches_text(result.stdout, expected, literal):
            return _check("python_behavior", "verified_failed", "Python did not produce the requested output in Docker.", paths)
        return _check("python_behavior", "verified_passed", "Observed the requested Python output in Docker.", paths)


class _StopRun(KeyboardInterrupt):
    """Cooperative stop through the runner's existing rollback/cancellation boundary."""


@dataclass
class _Run:
    run_id: str
    session_id: str
    workspace_id: str
    root: Path
    request: SubmitTurnRequest
    message_id: str
    state: dict[str, Any]
    targets: tuple[str, ...] = ()
    scope: set[str] = field(default_factory=set)
    intake: Any = None
    approved_files: dict[str, str | None] = field(default_factory=dict)
    delete_only: bool = False
    permitted: set[tuple[str, str | None, str]] = field(default_factory=set)
    touched: dict[str, tuple[bytes | None, str | None]] = field(default_factory=dict)
    tools: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    checkpoint_id: str | None = None
    thread: threading.Thread | None = None
    pause: bool = False
    cancel_event: threading.Event = field(default_factory=threading.Event)
    stop: str | None = None
    gate: dict | None = None
    dispatch: int = 0
    model_context: str = ""
    provider_settings: dict = field(default_factory=dict)
    api_key: str | None = None


class _VisibleText:
    """Strip inline think tags even when split across provider chunks."""

    def __init__(self, emit: Callable[[str], None]) -> None:
        self.emit = emit
        self.pending = ""
        self.hidden = False

    def feed(self, text: str, *, final: bool = False) -> None:
        self.pending += text
        tags = ("<think>", "</think>")
        while match := _THINK_TAG.search(self.pending):
            if not self.hidden:
                self.emit(self.pending[:match.start()])
            self.hidden = not match[0].startswith("</")
            self.pending = self.pending[match.end():]
        keep = 0
        if not final:
            tail = self.pending.lower()
            keep = max((i for tag in tags for i in range(1, len(tag)) if tail.endswith(tag[:i])), default=0)
        end = len(self.pending) - keep
        if end and not self.hidden and not (final and self.pending.lower().startswith("<think")):
            self.emit(self.pending[:end])
        self.pending = self.pending[end:]


def _invoke(method: Callable, first: Any, kwargs: dict[str, Any], *, zero_arg: bool = False) -> Any:
    try:
        parameters = signature(method).parameters
    except (TypeError, ValueError):
        return method(first, **kwargs)
    if zero_arg and not parameters:
        return method()
    if not any(p.kind == Parameter.VAR_KEYWORD for p in parameters.values()):
        kwargs = {key: value for key, value in kwargs.items() if key in parameters}
    return method(first, **kwargs)


def _provider_detail(exc: Exception) -> str:
    if isinstance(exc, HTTPError):
        return f"HTTP {exc.code}."
    # The streaming adapter suppresses the raw exception in tracebacks, but retains its type.
    underlying = (exc.__cause__ or exc.__context__) if isinstance(exc, ProviderError) else exc
    if isinstance(underlying, URLError) and not isinstance(underlying, HTTPError):
        underlying = underlying.reason
    detail = str(exc).strip() if isinstance(exc, ProviderError) else ""
    transport = ""
    if isinstance(underlying, ConnectionRefusedError):
        transport = "Connection refused."
    elif isinstance(underlying, TimeoutError):
        transport = "Connection timed out."
    elif isinstance(underlying, ConnectionError):
        transport = str(underlying).strip() or "Connection interrupted."
    elif isinstance(underlying, (OSError, HTTPException)) and not isinstance(underlying, HTTPError):
        transport = "Could not connect to the configured endpoint."
    if transport and transport.rstrip(".").casefold() not in detail.casefold():
        detail = f"{detail} {transport}".strip()
    return detail or "The provider could not complete the request."


class _StreamingClient:
    def __init__(
        self, client: Any, emit: Callable[[str], None], boundary: Callable[[], None], cancel_event: threading.Event,
        provider_error: Callable[[Exception], ProviderError],
    ) -> None:
        self.client, self.emit, self.boundary, self.cancel_event = client, emit, boundary, cancel_event
        self.provider_error = provider_error

    def serialized_history_chars(self, messages: list[dict]) -> int:
        measure = getattr(self.client, "serialized_history_chars", None)
        return measure(messages) if callable(measure) else len(json.dumps(messages))

    def chat(self, messages: list[dict], **kwargs: Any) -> ModelResponse:
        self.boundary()
        try:
            return self._chat(messages, **kwargs)
        except (ProviderError, OSError, HTTPException) as exc:
            raise self.provider_error(exc) from None

    def _chat(self, messages: list[dict], **kwargs: Any) -> ModelResponse:
        stream = getattr(self.client, "chat_stream", None)
        visible = _VisibleText(self.emit)
        chunks: list[str] = []

        def add(text: str) -> None:
            self.boundary()
            if text:
                chunks.append(text)
                visible.feed(text)

        if callable(stream):
            try:
                params = signature(stream).parameters
            except (TypeError, ValueError):
                params = {}
            if "on_text_delta" in params:
                kwargs["on_text_delta"] = add
            elif "on_delta" in params:
                kwargs["on_delta"] = add
            if "response_schema" in params and "response_format" in kwargs:
                kwargs["response_schema"] = kwargs.pop("response_format")
            if "cancel_event" in params:
                kwargs["cancel_event"] = self.cancel_event
            value = _invoke(stream, messages, kwargs)
        else:
            value = _invoke(self.client.chat, messages, kwargs)
        response: ModelResponse | None = None

        def consume(item: Any) -> None:
            nonlocal response
            if isinstance(item, ModelResponse):
                response = item
            elif isinstance(item, str):
                add(item)
            elif item is not None:
                get = item.get if isinstance(item, Mapping) else lambda key, default=None: getattr(item, key, default)
                final = get("response") or get("final_response")
                if isinstance(final, ModelResponse):
                    response = final
                delta = get("text_delta") or get("delta") or get("text") or get("content")
                kind = str(get("kind") or get("type") or "").lower()
                if isinstance(delta, str) and not any(word in kind for word in ("reasoning", "thinking", "tool", "done", "final")):
                    add(delta)
                if isinstance(item, Mapping) and "tool_calls" in item:
                    response = ModelResponse(content=item.get("content") or "", tool_calls=normalize_tool_calls(item["tool_calls"]),
                                             finish_reason=item.get("finish_reason") or "stop")

        if not isinstance(value, (str, bytes, Mapping, ModelResponse)) and hasattr(value, "__iter__"):
            iterator = iter(value)
            try:
                while True:
                    try:
                        item = next(iterator)
                    except StopIteration as exc:
                        consume(exc.value)
                        break
                    self.boundary()
                    consume(item)
            finally:
                close = getattr(iterator, "close", None)
                if close is not None:
                    close()
        else:
            consume(value)
        self.boundary()
        if response is None:
            if not chunks:
                raise ProviderError("Provider did not return visible output or a final response.")
            response = ModelResponse(content="".join(chunks), finish_reason="stop")
        if not chunks:
            visible.feed(response.content)
        visible.feed("", final=True)
        return replace(response, content=re.sub(r"<think\s*>.*?(?:</think\s*>|\Z)", "", response.content, flags=re.I | re.S))

class _LocalLease:
    def __init__(self, base: Path, key: str) -> None:
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = base / f"{key}.lock"
        if path.resolve() != path:
            raise ServiceError(409, "The AppData lock path is not private.")
        self.handle = path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self.handle.close()
            raise

    def release(self) -> None:
        self.handle.close()


def _lease(base: Path, key: str) -> Any:
    cls = getattr(_module("workspace_registry"), "WorkspaceWriteLease", _LocalLease)
    try:
        return cls(base, key)
    except (OSError, RuntimeError):
        raise ServiceError(409, "This workspace or AppData instance already has a writer.", "writer_busy") from None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _cloud_url(value: object) -> str:
    url = _text(value, "Cloud planner URL", limit=512)
    parsed = urlsplit(url)
    if (
        not parsed.hostname or parsed.scheme not in {"http", "https"} or parsed.username is not None
        or parsed.password is not None or parsed.query or parsed.fragment or "\\" in url
        or any(c.isspace() for c in url) or parsed.port == 0
        or (parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "::1", "localhost"})
    ):
        raise ServiceError(400, "Cloud planner URL must use HTTPS or loopback HTTP, without credentials.")
    return url.rstrip("/")


def _discovery_base_url(value: object, *, ollama: bool) -> str:
    message = ("Ollama discovery requires a loopback HTTP URL without credentials, a query, or a fragment." if ollama
               else "Model discovery requires HTTPS or loopback HTTP without credentials, a query, or a fragment.")
    url = _text(value, "Provider base URL", limit=512)
    try:
        parsed = urlsplit(url)
        hostname, port = parsed.hostname, parsed.port
        if not hostname or any(c in "\\?#" or ord(c) <= 32 or ord(c) == 127 for c in url) or port == 0:
            raise ValueError
        host = f"[{hostname}]" if ":" in hostname else hostname
        if not hostname.isascii() or not re.fullmatch(re.escape(host) + r"(?::[0-9]+)?", parsed.netloc, re.I):
            raise ValueError
        if parsed.scheme == "http":
            if hostname not in {"localhost", "127.0.0.1", "::1"}:
                raise ValueError
            if hostname == "localhost":
                host = "127.0.0.1"
        elif parsed.scheme != "https" or ollama:
            raise ValueError
    except ValueError:
        raise ServiceError(400, message) from None
    if port is not None:
        host += f":{port}"
    return parsed._replace(netloc=host).geturl().rstrip("/")


def _openai_model_list_url(base_url: str) -> str:
    path = urlsplit(base_url).path.rstrip("/")
    return base_url.rstrip("/") + ("/v1/models" if path in {"", "/api"} else "/models")


def _cloud_presets() -> dict[str, EndpointConfig]:
    from hivo.providers import (
        cerebras_orchestrator, gemini_orchestrator, groq_orchestrator, nvidia_nim_orchestrator, openrouter_orchestrator,
    )

    return {
        "openai": EndpointConfig(
            "openai_compat", os.environ.get("HIVO_CLOUD_BASE_URL") or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1",
            os.environ.get("HIVO_CLOUD_MODEL") or "gpt-4o-mini", api_key_env="OPENAI_API_KEY",
        ),
        "groq": groq_orchestrator(), "nvidia": nvidia_nim_orchestrator(), "openrouter": openrouter_orchestrator(),
        "cerebras": cerebras_orchestrator(), "gemini": gemini_orchestrator(),
        "deepseek": EndpointConfig("openai_compat", "https://api.deepseek.com/v1", "deepseek-chat", api_key_env="DEEPSEEK_API_KEY"),
    }


class MiniHivoDesktopService:
    """Own SQLite state and serialize mutations per canonical workspace.

    Factories accept an EndpointConfig (or no arguments for scripted tests). An optional
    verifier implements verify(root, target_paths, request_text) and returns check record(s).
    Swarm verification uses its default sandbox unless a sandbox executor is injected.
    Terminal test execution is off unless the host enables allowTestRuns (or HIVO_STUDIO_ALLOW_TEST_RUNS=1).
    """

    def __init__(
        self, app_data_dir: str | Path, *, orchestrator_client_factory: Callable | None = None,
        worker_client_factory: Callable | None = None, web_verifier: Any = None, python_verifier: Any = None,
        sandbox_executor: SandboxExecutor | None = None, safety_settings: Mapping[str, object] | None = None,
    ) -> None:
        self.app_data_dir = Path(app_data_dir).expanduser().resolve()
        self.app_data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db_path = self.app_data_dir / "state.sqlite3"
        self.scratch_dir = self.app_data_dir / "scratch"
        self._changed = threading.Condition(threading.RLock())
        locks = self.app_data_dir / "locks"
        if locks.resolve() != locks:
            raise ServiceError(409, "AppData locks must not be redirected.")
        self._authority = _lease(locks, "desktop-authority")
        self._closed = False
        self._closing = False
        self._writers: dict[str, tuple[Path, Any]] = {}
        self._active: dict[str, _Run] = {}
        self._ephemeral: deque[dict] = deque(maxlen=1024)
        self._orchestrator_factory = orchestrator_client_factory
        self._worker_factory = worker_client_factory
        self._web_verifier = web_verifier
        self._python_verifier = python_verifier
        self._sandbox_executor = sandbox_executor
        self.safety_settings = {"allowTestRuns": (
            os.environ.get("HIVO_STUDIO_ALLOW_TEST_RUNS") == "1" if safety_settings is None
            else safety_settings.get("allowTestRuns") is True
        )}
        self._docker_python = _DockerPythonVerifier(self.scratch_dir / "python")
        self._keys: dict[tuple[str, str], str] = {}
        self._memory = None
        self._db: sqlite3.Connection | None = None
        try:
            if any(path.resolve() != path for path in (
                self.db_path, self.scratch_dir, self.db_path.with_name("state.sqlite3-wal"),
                self.db_path.with_name("state.sqlite3-shm"), self.db_path.with_name("state.sqlite3-journal"),
            )):
                raise ServiceError(409, "AppData files must not be filesystem links.")
            self._db = sqlite3.connect(self.db_path, check_same_thread=False, timeout=5)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = FULL")
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.executescript(_SCHEMA)
            self._db.execute("""CREATE TABLE IF NOT EXISTS project_memory (
                memory_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, kind TEXT NOT NULL,
                title TEXT NOT NULL, content TEXT NOT NULL, source_type TEXT NOT NULL,
                source_path TEXT, source_sha256 TEXT, verified INTEGER NOT NULL DEFAULT 0,
                stale INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            )""")
            memory_cls = getattr(_module("project_memory"), "ProjectMemoryStore", None)
            if memory_cls is not None:
                try:
                    self._memory = memory_cls(self._db)
                except RuntimeError as exc:
                    if "FTS5" not in str(exc):
                        raise
            self._presets = _cloud_presets()
            saved = self._db.execute("SELECT body FROM studio_settings WHERE name='providers'").fetchone()
            preset = os.environ.get("HIVO_CLOUD_PRESET", "openai")
            preset = preset if preset in self._presets else "openai"
            cloud, local = self._presets[preset], ollama_worker()
            self._settings = json.loads(saved[0]) if saved else {
                "mode": "auto", "cloud_preset": preset,
                "cloud_planner": {"base_url": _cloud_url(cloud.base_url), "model": cloud.model},
                "ollama": {
                    "base_url": _validate_local_url(os.environ.get("OLLAMA_BASE_URL") or local.base_url),
                    "model": os.environ.get("HIVO_WORKER_MODEL") or os.environ.get("OLLAMA_MODEL") or local.model,
                },
            }
            _validate_local_model_tag(self._settings["ollama"]["model"])
            with self._changed:
                self._reconcile()
        except BaseException:
            if self._db is not None:
                self._db.close()
            self._authority.release()
            raise

    def __enter__(self) -> MiniHivoDesktopService:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        with self._changed:
            if self._closed:
                return
            self._closing = True
            threads = [run.thread for run in self._active.values() if run.thread is not None]
            for run in self._active.values():
                run.stop = "cancelled"
                run.cancel_event.set()
            self._changed.notify_all()
            self._close_if_idle()
        deadline = time.monotonic() + 3
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(max(0, deadline - time.monotonic()))

    def _close_if_idle(self) -> None:
        if self._closing and not self._writers and not self._closed:
            self._db.close()
            self._authority.release()
            self._closed = True

    def wake_event_streams(self) -> None:
        with self._changed:
            self._changed.notify_all()

    def _workspace(self, wid: str) -> sqlite3.Row:
        row = self._db.execute("SELECT * FROM studio_workspaces WHERE workspace_id=?", (wid,)).fetchone()
        if row is None:
            raise ServiceError(404, "Workspace not found.")
        return row

    def _root(self, wid: str) -> Path:
        root = Path(self._workspace(wid)["path"])
        if not root.is_dir() or root.resolve() != root or self._overlaps(root, self.app_data_dir):
            raise ServiceError(409, "The registered workspace is unavailable or has changed location.")
        return root

    @staticmethod
    def _overlaps(a: Path, b: Path) -> bool:
        return a.is_relative_to(b) or b.is_relative_to(a)

    def _workspace_record(self, row: sqlite3.Row) -> dict:
        try:
            self._root(row["workspace_id"])
            available = True
        except (ServiceError, OSError):
            available = False
        return WorkspaceRecord(
            row["workspace_id"], row["name"], row["path"], row["created_at"], row["last_opened_at"], available,
        ).to_dict()

    def list_workspaces(self) -> list[dict]:
        with self._changed:
            return [self._workspace_record(row) for row in self._db.execute(
                "SELECT * FROM studio_workspaces ORDER BY last_opened_at DESC, workspace_id",
            )]

    def open_workspace(self, path: object) -> dict:
        raw_path = _text(path, "Workspace path", limit=4096)
        try:
            root = Path(raw_path).expanduser().resolve(strict=True)
        except (OSError, RuntimeError):
            raise ServiceError(400, "Workspace path must be an accessible directory.") from None
        if not root.is_dir() or self._overlaps(root, self.app_data_dir):
            raise ServiceError(400, "Workspace and AppData must be separate existing directories.")
        key = os.path.normcase(str(root))
        compute_id = getattr(_module("workspace_registry"), "compute_workspace_id", None)
        workspace_id = compute_id(root) if compute_id else "ws_" + sha256_hex(key)[:16]
        with self._changed:
            existing = self._db.execute("SELECT workspace_id FROM studio_workspaces WHERE path_key=?", (key,)).fetchone()
            wid = existing[0] if existing else workspace_id
            now = utc_now()
            with self._db:
                self._db.execute(
                    """INSERT INTO studio_workspaces VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(path_key) DO UPDATE SET last_opened_at=excluded.last_opened_at""",
                    (wid, str(root), key, root.name or root.anchor, now, now),
                )
            if wid not in self._writers:
                self._reconcile(wid)
            return self._workspace_record(self._workspace(wid))

    def _take_writer(self, wid: str, root: Path) -> None:
        if self._closing:
            raise ServiceError(503, "The desktop runtime is shutting down.")
        if any(self._overlaps(root, active) for active, _ in self._writers.values()):
            raise ServiceError(409, "Another run owns this workspace's writer lease.", "writer_busy")
        self._writers[wid] = root, _lease(self.app_data_dir / "locks", wid)

    def _release_writer(self, wid: str) -> None:
        _, lease = self._writers.pop(wid)
        lease.release()
        self._close_if_idle()
        self._changed.notify_all()

    def _walk(self, root: Path) -> Iterator[tuple[str, Path, bool]]:
        for directory, dirs, names in os.walk(root, followlinks=False):
            folder = Path(directory)
            allowed = []
            for entries, is_dir in ((sorted(dirs), True), (sorted(names), False)):
                for name in entries:
                    raw = (folder / name).relative_to(root).as_posix()
                    try:
                        item = _path(root, raw)
                        mode = item.lstat().st_mode
                        if is_dir and stat.S_ISDIR(mode):
                            allowed.append(name)
                        elif is_dir or not stat.S_ISREG(mode):
                            continue
                        yield raw, item, is_dir
                    except (OSError, ServiceError):
                        continue
            dirs[:] = allowed

    def list_files(self, wid: str) -> list[dict]:
        with self._changed:
            root = self._root(wid)
        result = []
        for path, target, is_dir in self._walk(root):
            try:
                result.append({"path": path, "name": target.name, "type": "directory" if is_dir else "file",
                               "kind": "directory" if is_dir else "file", "size": None if is_dir else target.stat().st_size})
            except OSError:
                continue
            if len(result) >= 2000:
                break
        return result

    def _inspection_output(self, raw: bytes, limit: int, *, patch_root: Path | None = None,
                           graph: bool = False) -> tuple[str, bool]:
        public = raw if patch_root is None else _public_git_patch(patch_root, raw, graph=graph)
        redacted = self._safe(public.decode("utf-8", errors="replace")).encode("utf-8")
        return redacted[:limit].decode("utf-8", errors="ignore"), max(len(raw), len(redacted)) > limit

    def get_git_status(self, wid: str) -> dict:
        with self._changed:
            root = self._root(wid)
        try:
            git = _workspace_git(root, time.monotonic() + 8)
            if git is None:
                return {"is_repo": False, "branch": None, "status_text": "Not a git repository.", "changed_files": []}
            branch = git.run("branch", "--show-current", limit=4096)
            if branch.returncode or not branch.stdout.strip():
                branch = git.run("rev-parse", "--short", "HEAD", limit=4096)
            raw = git.run("status", "--porcelain=v1", "-uall", "-z")
            if raw.returncode:
                raise OSError("Git status did not complete.")
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            raise ServiceError(503, "Git status could not be collected within the inspection limits.") from None
        # NUL framing preserves spaces, Unicode and renames without guessing at Git's printed quoting.
        records = iter(raw.stdout[:_GIT_OUTPUT_LIMIT].split(b"\0")[:-1])
        changed, lines = [], []
        for record in records:
            if len(record) < 4 or record[2:3] != b" ":
                continue
            code = record[:2].decode("ascii", errors="replace")
            path = record[3:]
            before = None
            if "R" in code or "C" in code:
                before = next(records, None)
                if before is None:
                    break
            if not _git_path_allowed(root, path) or (before is not None and not _git_path_allowed(root, before)):
                continue
            name = path.decode("utf-8")
            rendered = _status_path(name)
            if before is not None:
                rendered = f"{_status_path(before.decode('utf-8'))} -> {rendered}"
            changed.append(self._safe(name))
            lines.append(f"{code} {rendered}")
        summary = "\n".join(lines) or "Working tree clean."
        if len(raw.stdout) > _GIT_OUTPUT_LIMIT:
            summary += "\n[Git status truncated.]"
        branch_name = self._inspection_output(branch.stdout.strip(), 4096)[0] if branch.returncode == 0 else ""
        return {"is_repo": True, "branch": branch_name or None,
                "status_text": self._inspection_output(summary.encode("utf-8"), _GIT_OUTPUT_LIMIT)[0], "changed_files": changed}

    def get_git_diff(self, wid: str) -> dict:
        with self._changed:
            root = self._root(wid)
        try:
            git = _workspace_git(root, time.monotonic() + 8)
            if git is None:
                return {"is_repo": False, "diff": "", "truncated": False}
            result = git.run("diff", "--", ".")
            if result.returncode:
                raise OSError("Git diff did not complete.")
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            raise ServiceError(503, "Git diff could not be collected within the inspection limits.") from None
        text, truncated = self._inspection_output(result.stdout, _GIT_OUTPUT_LIMIT, patch_root=root)
        return {"is_repo": True, "diff": text, "truncated": truncated}

    def _run_isolated_tests(self, root: Path, args: list[str], deadline: float) -> subprocess.CompletedProcess[bytes]:
        from .docker_sandbox import DEFAULT_IMAGE

        env = _inspection_env(root)
        docker = _inspection_executable("docker", root, env)
        if self.scratch_dir.resolve() != self.scratch_dir or any(ch in str(self.scratch_dir) for ch in ',"\r\n'):
            raise OSError("The test staging directory is unavailable.")
        stage = self.scratch_dir / _id("terminal")
        stage.mkdir(parents=True, mode=0o700)
        container = _id("studio-tests")
        try:
            total = 0
            for count, (rel, source, is_dir) in enumerate(self._walk(root), 1):
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(["python", "-m", "unittest"], 15)
                if count > 2000:
                    raise OSError("The workspace is too large to stage for testing.")
                target = stage / rel
                if is_dir:
                    target.mkdir(exist_ok=True)
                else:
                    data = _read(source)
                    if data is not None:
                        total += len(data)
                        if total > 64 * 1024 * 1024:
                            raise OSError("The workspace is too large to stage for testing.")
                        target.write_bytes(data)
            argv = [docker, "run", "--rm", "--pull=never", "--name", container, "--network=none", "--read-only",
                    "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=64", "--cpus=1", "--memory=512m",
                    "--mount", f"type=bind,source={stage},target=/workspace,readonly", "--workdir=/workspace",
                    "--tmpfs", "/scratch:rw,noexec,nosuid,nodev,size=16m", "--env", "TMPDIR=/scratch", DEFAULT_IMAGE,
                    "timeout", "--signal=KILL", "14s", "python", "-B", "-m", "unittest", *args]
            return _capture_inspection(argv, root, env, deadline, _COMMAND_OUTPUT_LIMIT)
        except subprocess.TimeoutExpired:
            try:
                _capture_inspection([docker, "rm", "--force", container], root, env, time.monotonic() + 1, 4096)
            except (OSError, subprocess.SubprocessError):
                pass
            raise
        finally:
            shutil.rmtree(stage, ignore_errors=True)

    def run_workspace_command(self, wid: str, data: Mapping) -> dict:
        with self._changed:
            root = self._root(wid)
        raw = data.get("command")
        if not isinstance(raw, str) or not raw.strip() or len(raw) > 500:
            raise ServiceError(400, "Command must be a non-empty string of at most 500 characters.")
        command = raw.strip()
        result = {"command": self._safe(command), "cwd": self._safe(str(root)), "risk": "safe", "status": "failed",
                  "exit_code": None, "stdout": "", "stderr": "", "message": ""}
        try:
            if _SHELL_OPERATOR.search(raw):
                raise ValueError("Shell composition is not allowed.")
            args = shlex.split(command, posix=os.name != "nt")
            if os.name == "nt":
                args = [arg[1:-1] if len(arg) >= 2 and arg[0] == arg[-1] and arg[0] in "'\"" else arg for arg in args]
            if args[:1] == ["git"]:
                kind, argv = "git", _git_command_args(root, args[1:])
            elif args in (["python", "--version"], ["python", "-V"]):
                kind, argv = "python", [sys.executable, "-I", "-S", args[1]]
            elif args[:3] == ["python", "-m", "py_compile"] and len(args) > 3:
                paths = [_command_path(root, path, allow_root=False) for path in args[3:]]
                if any(path.startswith("-") for path in args[3:]):
                    raise ValueError("Compile accepts relative file names only.")
                kind, argv = "python", [sys.executable, "-I", "-S", "-B", "-X", "utf8", "-c", _COMPILE_ONLY, str(_MAX_FILE), *paths]
            elif args[:3] == ["python", "-m", "unittest"] and self.safety_settings["allowTestRuns"]:
                kind, argv = "unittest", _unittest_args(root, args[3:])
            else:
                raise ValueError("Command is not allowlisted.")
        except (ServiceError, OSError, ValueError):
            return {**result, "status": "blocked", "risk": "dangerous", "message": _BLOCKED_COMMAND}

        patch_root = root if kind == "git" and argv[0] in {"diff", "log", "show"} else None
        graph = patch_root is not None and "--graph" in argv
        deadline = time.monotonic() + 15
        try:
            if kind == "git":
                git = _WorkspaceGit(root, deadline)
                if not git.prepare():
                    return {**result, "message": "Not a git repository."}
                process = git.run(*argv, limit=_COMMAND_OUTPUT_LIMIT)
            elif kind == "unittest":
                process = self._run_isolated_tests(root, argv, deadline)
            else:
                process = _capture_inspection(argv, root, _inspection_env(root), deadline, _COMMAND_OUTPUT_LIMIT)
        except subprocess.TimeoutExpired as exc:
            return {**result, "stdout": self._inspection_output(exc.stdout or b"", _COMMAND_OUTPUT_LIMIT,
                                                                 patch_root=patch_root, graph=graph)[0],
                    "stderr": self._inspection_output(exc.stderr or b"", _COMMAND_OUTPUT_LIMIT)[0],
                    "message": "Command exceeded the 15-second inspection deadline."}
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            if kind == "unittest":
                return {**result, "status": "blocked", "message": "The workspace could not be staged for isolated test execution."}
            return {**result, "message": "The inspection command could not be run."}
        stdout, stdout_truncated = self._inspection_output(process.stdout, _COMMAND_OUTPUT_LIMIT,
                                                           patch_root=patch_root, graph=graph)
        stderr, stderr_truncated = self._inspection_output(process.stderr, _COMMAND_OUTPUT_LIMIT)
        if kind == "unittest" and process.returncode == 125:
            return {**result, "status": "blocked", "message": "Isolated test execution requires a locally available Docker image."}
        status = "completed" if process.returncode == 0 else "failed"
        message = "Read-only check completed." if status == "completed" else f"Check exited with code {process.returncode}."
        if stdout_truncated or stderr_truncated:
            message += " Output was truncated."
        return {**result, "status": status, "exit_code": process.returncode, "stdout": stdout, "stderr": stderr, "message": message}

    def get_file(self, wid: str, rel: str) -> dict:
        with self._changed:
            root = self._root(wid)
        target = _path(root, rel)
        data = _read(target)
        if data is None:
            raise ServiceError(404, "Workspace file not found.")
        try:
            content = None if b"\x00" in data else data.decode("utf-8-sig")
        except UnicodeError:
            content = None
        return {"path": target.relative_to(root).as_posix(), "content": content, "binary": content is None,
                "size": len(data), "sha256": _hash(data)}

    def preview_file(self, wid: str, rel: str) -> tuple[bytes, str]:
        with self._changed:
            root = self._root(wid)
        target = _path(root, rel)
        if target.is_dir():
            target = _path(root, target.relative_to(root).as_posix() + "/index.html")
        mime = _MIME.get(target.suffix.lower())
        if mime is None:
            raise ServiceError(403, "This file type is not enabled for preview.")
        data = _read(target)
        if data is None:
            raise ServiceError(404, "Preview file not found.")
        return data, mime

    def _session(self, sid: str) -> sqlite3.Row:
        row = self._db.execute("SELECT * FROM studio_sessions WHERE session_id=?", (sid,)).fetchone()
        if row is None:
            raise ServiceError(404, "Session not found.")
        return row

    def require_session(self, sid: str) -> dict:
        with self._changed:
            return dict(self._session(sid))

    @staticmethod
    def _summary(row: sqlite3.Row, state: dict | None = None) -> dict:
        result = dict(row)
        result.pop("seq", None)
        run = state["run"] if state else None
        result.update(status=run["status"] if run else "idle", active_run_id=run["run_id"] if run and run["status"] not in _TERMINAL else None)
        return result

    def _latest(self, sid: str) -> dict | None:
        row = self._db.execute("SELECT state FROM studio_runs WHERE session_id=? ORDER BY rowid DESC LIMIT 1", (sid,)).fetchone()
        return json.loads(row[0]) if row else None

    def list_sessions(self, wid: str) -> list[dict]:
        with self._changed:
            self._workspace(wid)
            rows = self._db.execute("SELECT * FROM studio_sessions WHERE workspace_id=? ORDER BY updated_at DESC, rowid DESC", (wid,))
            return [self._summary(row, self._latest(row["session_id"])) for row in rows]

    def create_session(self, wid: str, title: object = None) -> dict:
        title = _text(title, "Session title", limit=200) if title is not None else "New chat"
        with self._changed, self._db:
            self._workspace(wid)
            sid, now = _id("session"), utc_now()
            self._db.execute("INSERT INTO studio_sessions VALUES (?, ?, ?, ?, ?, 0)", (sid, wid, title, now, now))
            summary = self._summary(self._session(sid))
            self._event(wid, sid, None, "session.snapshot", summary)
            return summary

    def _checkpoint_record(self, row: sqlite3.Row) -> dict:
        files = [r[0] for r in self._db.execute(
            "SELECT DISTINCT path FROM studio_mutations WHERE checkpoint_id=? ORDER BY path", (row["checkpoint_id"],),
        )]
        return {**dict(row), "files": files, "target_files": files, "restored": bool(row["restored_at"])}

    def get_session(self, sid: str) -> dict:
        with self._changed, self._db:
            row = self._session(sid)
            state = self._latest(sid)
            if state is not None and state["run"]["status"] in _TERMINAL:
                self._refresh_closed_diffs(row["workspace_id"], sid, state)
            messages = [json.loads(r[0]) for r in self._db.execute("SELECT body FROM studio_messages WHERE session_id=? ORDER BY rowid", (sid,))]
            checkpoints = [self._checkpoint_record(r) for r in self._db.execute(
                "SELECT * FROM studio_checkpoints WHERE session_id=? ORDER BY rowid DESC", (sid,),
            )]
            summary = self._summary(row, state)
            return {
                **summary, "session": summary, "messages": messages, "run": state["run"] if state else None,
                "plan": state["plan"] if state else None, "diffs": list(state["diffs"].values()) if state else [],
                "approvals": list(state["approvals"].values()) if state else [],
                "clarifications": list(state["clarifications"].values()) if state else [],
                "verification": state["verification"] if state else [], "checkpoints": checkpoints,
                "active_agents": list(state["active_agents"].values()) if state else [],
                "slash_commands": [spec.to_dict() for spec in SLASH_COMMANDS], "last_event_seq": self._session(sid)["seq"],
            }

    def _event(self, wid: str, sid: str, rid: str | None, kind: str, payload: dict) -> dict:
        seq = self._db.execute("UPDATE studio_sessions SET seq=seq+1 WHERE session_id=? RETURNING seq", (sid,)).fetchone()[0]
        ephemeral = kind == "message.delta"
        event = ServerEventEnvelope(_id("event"), wid, sid, rid, seq, kind, ephemeral, utc_now(), payload).to_dict()
        if ephemeral:
            self._ephemeral.append(event)
        else:
            self._db.execute("INSERT INTO studio_events VALUES (?, ?, ?)", (sid, seq, _json(event)))
        self._changed.notify_all()
        return event

    def event_batches(
        self, sid: str, after: int, *, ephemeral_after: int, stop: Callable[[], bool], heartbeat: float = 10,
    ) -> Iterator[list[dict]]:
        watch_at = time.monotonic()
        while True:
            with self._changed:
                until = time.monotonic() + heartbeat
                while True:
                    if self._closing or stop():
                        return
                    now = time.monotonic()
                    if now >= watch_at:
                        latest = self._latest(sid)
                        if latest and latest["run"]["status"] in _TERMINAL:
                            with self._db:
                                self._refresh_closed_diffs(latest["run"]["workspace_id"], sid, latest)
                        watch_at = now + 1
                    persisted = [json.loads(row[0]) for row in self._db.execute(
                        "SELECT body FROM studio_events WHERE session_id=? AND seq>? ORDER BY seq LIMIT 256", (sid, after),
                    )]
                    transient = [e for e in self._ephemeral if e["session_id"] == sid and e["seq"] > max(after, ephemeral_after)]
                    items = sorted(persisted + transient, key=lambda e: e["seq"])[:256]
                    if items:
                        after = items[-1]["seq"]
                        break
                    remaining = until - time.monotonic()
                    if remaining <= 0:
                        break
                    self._changed.wait(min(remaining, max(0, watch_at - time.monotonic())))
            yield items

    def _key(self, settings: dict) -> str | None:
        return self._endpoint_key(settings["cloud_preset"], settings["cloud_planner"]["base_url"])

    def _endpoint_key(self, preset: str, url: str) -> str | None:
        registered = self._keys.get((preset, url))
        cfg = self._presets.get(preset)
        if registered is not None or cfg is None or url != cfg.base_url:
            return registered
        return (os.environ.get("HIVO_CLOUD_API_KEY") if preset == "openai" else None) or os.environ.get(cfg.api_key_env or "")

    def _discovery_key(self, preset: str, model_url: str) -> str | None:
        cfg = self._presets.get(preset)
        if cfg is None:
            return None
        # Preserve equivalent discovery URLs (e.g. a root URL and its /v1 form) without sharing keys across endpoints.
        candidates = [base for saved_preset, base in self._keys if preset == saved_preset] + [cfg.base_url]
        for base in candidates:
            try:
                candidate = _openai_model_list_url(_discovery_base_url(base, ollama=False))
            except ServiceError:
                continue
            if candidate == model_url:
                return self._endpoint_key(preset, base)
        return None

    def get_provider_settings(self) -> dict:
        with self._changed:
            settings = json.loads(_json(self._settings))
            settings["cloud_planner"]["configured"] = bool(self._key(settings)) or self._orchestrator_factory is not None
            settings["ollama_base_url"] = settings["ollama"]["base_url"]
            settings["worker_model"] = settings["ollama"]["model"]
            settings["keys_saved"] = sorted({preset for preset, _ in self._keys})
            if settings["mode"] == "local_only" or (settings["mode"] == "auto" and settings["cloud_preset"] == "openai"
                                                       and not settings["cloud_planner"]["configured"]):
                settings["cloud_preset"] = "local_only"
            return settings

    @staticmethod
    def _checked_key(value: object) -> str:
        key = _text(value, "API key", limit=4096)
        if not key.isascii() or not key.isprintable() or any(char.isspace() for char in key):
            raise ServiceError(400, "API key contains invalid characters.")
        return key

    def register_provider_secret(self, preset: str, value: object) -> None:
        key = self._checked_key(value)
        with self._changed:
            if preset not in self._presets:
                raise ServiceError(404, "Unknown cloud provider preset.")
            cloud = self._settings["cloud_planner"]
            cfg = self._presets[preset]
            # Vault keys name a provider, not an arbitrary HTTP destination.
            if preset == self._settings["cloud_preset"] and cloud["base_url"] != cfg.base_url:
                raise ServiceError(409, "Register a separate in-memory key for the custom endpoint.")
            self._keys[(preset, cfg.base_url)] = key

    def forget_provider_secret(self, preset: str) -> None:
        with self._changed:
            if preset not in self._presets:
                raise ServiceError(404, "Unknown cloud provider preset.")
            self._keys = {key: value for key, value in self._keys.items() if key[0] != preset}

    def set_provider_settings(self, data: Mapping) -> dict:
        with self._changed:
            settings = json.loads(_json(self._settings))
            cloud, worker = data.get("cloud_planner", data.get("orchestrator", {})), data.get("ollama", data.get("worker", {}))
            if not isinstance(cloud, Mapping) or not isinstance(worker, Mapping):
                raise ServiceError(400, "Provider configurations must be JSON objects.")
            preset = data.get("cloud_preset", settings["cloud_preset"])
            mode = data.get("mode", settings["mode"])
            if preset == "local_only":
                preset, mode = settings["cloud_preset"], "local_only"
            elif "cloud_preset" in data and "mode" not in data:
                mode = "auto"
            if not isinstance(preset, str) or preset not in self._presets or mode not in ("auto", "hybrid", "local_only"):
                raise ServiceError(400, "Unknown provider preset or execution mode.")
            if preset != settings["cloud_preset"]:
                cfg = self._presets[preset]
                settings["cloud_planner"] = {"base_url": cfg.base_url, "model": cfg.model}
            old_cloud, old_worker = settings["cloud_planner"], settings["ollama"]
            key = cloud.get("api_key", data.get("api_key", data.get("cloud_api_key")))
            if key is not None:
                key = self._checked_key(key)
            url = _cloud_url(cloud.get("base_url", data.get("cloud_base_url", old_cloud["base_url"])))
            model = _text(cloud.get("model", data.get("cloud_model", old_cloud["model"])), "Cloud model", limit=240)
            worker_url = _validate_local_url(worker.get("base_url", data.get("ollama_base_url", old_worker["base_url"])))
            worker_model = worker.get("model", data.get("worker_model", data.get("ollama_model", old_worker["model"])))
            _validate_local_model_tag(worker_model)
            if len(worker_model) > 240:
                raise ServiceError(400, "Worker model tag is too long.")
            if any(secret and any(secret in value for value in (url, model, worker_url, worker_model))
                   for secret in (*self._keys.values(), key)):
                raise ServiceError(400, "Do not include API keys in non-secret settings.")
            settings = {"mode": mode, "cloud_preset": preset, "cloud_planner": {"base_url": url, "model": model},
                        "ollama": {"base_url": worker_url, "model": worker_model}}
            with self._db:
                self._db.execute("INSERT OR REPLACE INTO studio_settings VALUES ('providers', ?)", (_json(settings),))
            self._settings = settings
            if key is not None:
                self._keys[(preset, url)] = key
            return self.get_provider_settings()

    @staticmethod
    def _probe(url: str, headers: dict | None = None, *, timeout: float = 2) -> dict:
        opener = build_opener(ProxyHandler({}), _NoRedirect())
        with opener.open(Request(url, headers=headers or {}), timeout=timeout) as response:
            raw = response.read(512_001)
            if len(raw) > 512_000:
                raise ValueError("Provider response exceeds the size limit.")
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Invalid diagnostic response.")
            return payload

    def discover_models(self, data: Mapping) -> dict:
        provider = data.get("provider_type", data.get("providerType", "ollama"))
        if provider not in ("ollama", "openai_compatible"):
            raise ServiceError(400, "Unknown model discovery provider type.")
        ollama = provider == "ollama"
        requested_key = data.get("api_key", data.get("apiKey"))
        key = None
        with self._changed:
            defaults = self._settings["ollama" if ollama else "cloud_planner"]
            preset = data.get("preset", self._settings["cloud_preset"])
            base_url = _discovery_base_url(data.get("base_url", data.get("baseUrl", defaults["base_url"])), ollama=ollama)
            url = base_url + "/api/tags" if ollama else _openai_model_list_url(base_url)
            if not ollama:
                if requested_key is not None and requested_key != "":
                    key = self._checked_key(requested_key)
                elif isinstance(preset, str):
                    key = self._discovery_key(preset, url)
        if key and key in base_url:
            raise ServiceError(400, "Do not include API keys in the provider URL.")
        extra_secret = key or (requested_key if isinstance(requested_key, str) else None)
        result = {"valid": False, "provider_type": provider, "base_url": self._safe(base_url, extra_secret),
                  "models": [], "error": None}
        try:
            payload = self._probe(url, {"Authorization": f"Bearer {key}"} if key else None, timeout=4 if ollama else 6)
            rows = payload.get("models" if ollama else "data")
            if not isinstance(rows, list):
                raise ValueError("Invalid provider model list.")
        except (OSError, HTTPException, ValueError, RecursionError) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            detail = ("The provider returned an invalid model list." if isinstance(exc, (ValueError, RecursionError))
                      else _provider_detail(exc))
            return {**result, "error": self._safe(detail, extra_secret)}

        models = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            ident = row.get("name" if ollama else "id")
            if not isinstance(ident, str) or not ident.strip() or len(ident) > 240 or not ident.isprintable():
                continue
            if ollama and _EMBEDDING_MODEL.search(ident.rsplit("/", 1)[-1].partition(":")[0]):
                continue
            display = row.get("name")
            if not isinstance(display, str) or not display.strip() or len(display) > 240 or not display.isprintable():
                display = ident
            model_id = self._safe(ident, extra_secret)
            if model_id and model_id not in models:
                models[model_id] = {"id": model_id, "name": self._safe(display, extra_secret) or model_id,
                                    "provider_id": provider, "is_local": ollama, "supports_tools": True}
            if len(models) >= 2000:
                break
        return {**result, "valid": True, "models": list(models.values())}

    def doctor(self) -> dict:
        with self._changed:
            settings, key = self._settings, self._key(self._settings)
        cloud = settings["cloud_planner"]
        if settings["mode"] == "local_only" or not key:
            cloud_status = {"status": "unconfigured", "detail": "No cloud key is needed for local-only Ollama runs."}
        else:
            try:
                self._probe(cloud["base_url"] + "/models", {"Authorization": f"Bearer {key}"})
                cloud_status = {"status": "ok", "detail": "Cloud planner endpoint accepted the configured key."}
            except (OSError, ValueError):
                cloud_status = {"status": "error", "detail": "Cloud planner endpoint could not be authenticated or reached."}
        ollama = settings["ollama"]
        try:
            model_rows = self._probe(ollama["base_url"] + "/api/tags").get("models", [])
            models = [r["name"] for r in model_rows if isinstance(r, dict) and isinstance(r.get("name"), str)]
            names = {m.casefold() for m in models}
            wanted = ollama["model"].casefold()
            installed = wanted in names or (":" not in wanted and wanted + ":latest" in names)
            ollama_status = {"status": "ok" if installed else "warn", "models": models,
                             "detail": "Ollama worker is ready." if installed else "Ollama is reachable but the worker model is not installed."}
        except (OSError, ValueError, TypeError):
            ollama_status = {"status": "error", "detail": "Ollama was not reachable at its configured loopback address."}
        docker_probe = getattr(_module("docker_sandbox"), "probe_docker_status", None)
        if docker_probe is not None:
            docker = docker_probe(timeout_sec=2).available
        else:
            try:
                docker = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=2,
                                        stdin=subprocess.DEVNULL, capture_output=True, check=False).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                docker = False
        browser_probe = getattr(_module("web_verifier"), "_headless_chromium", None)
        browser = False
        if browser_probe is not None:
            try:
                with browser_probe(2000):
                    browser = True
            except Exception:
                pass
        return {"checked_at": utc_now(), "cloud_planner": cloud_status, "ollama": ollama_status,
                "docker": {"status": "ok" if docker else "error", "detail": "Docker is reachable." if docker else "Docker is unavailable."},
                "chromium": {"status": "ok" if browser else "error", "detail": "Headless Chromium is ready." if browser else "Headless Chromium is unavailable."}}

    def _memory_rows(self, wid: str, root: Path) -> list[dict]:
        if self._memory is not None:
            return [entry.to_dict() for entry in self._memory.list_entries(wid, workspace_root=root, include_stale=True)]
        with self._db:
            for row in self._db.execute("SELECT * FROM project_memory WHERE workspace_id=? AND source_path IS NOT NULL AND stale=0", (wid,)):
                try:
                    current = _hash(_read(_path(root, row["source_path"])))
                except (ServiceError, OSError):
                    current = None
                if current != row["source_sha256"]:
                    self._db.execute("UPDATE project_memory SET stale=1, updated_at=? WHERE workspace_id=? AND memory_id=?", (utc_now(), wid, row["memory_id"]))
        return [ProjectMemoryEntry(**{**dict(row), "verified": bool(row["verified"]), "stale": bool(row["stale"])}).to_dict()
                for row in self._db.execute("SELECT * FROM project_memory WHERE workspace_id=? ORDER BY updated_at DESC, rowid DESC", (wid,))]

    def list_memory(self, wid: str) -> list[dict]:
        with self._changed:
            return self._memory_rows(wid, self._root(wid))

    def _safe(self, text: str, extra: str | None = None) -> str:
        text = re.sub(r"<think\b[^>]*>.*?(?:</think\s*>|\Z)", "", text, flags=re.I | re.S)
        with self._changed:
            for key in (*self._keys.values(), extra):
                if key:
                    text = text.replace(key, "[REDACTED]")
        return redact_sensitive_text(text)

    def _memory_event(self, wid: str, payload: dict, run: _Run | None = None) -> None:
        with self._db:
            for row in self._db.execute("SELECT session_id FROM studio_sessions WHERE workspace_id=?", (wid,)):
                rid = run.run_id if run is not None and row[0] == run.session_id else None
                self._event(wid, row[0], rid, "memory.updated", {"workspace_id": wid, **payload})

    def _store_memory(self, wid: str, kind: str, title: str, content: str, source: str,
                      path: str | None, sha: str | None) -> dict:
        with self._db:
            row = self._db.execute("SELECT * FROM project_memory WHERE workspace_id=? AND kind=? AND title=? AND source_type=? AND source_path IS ?",
                                   (wid, kind, title, source, path)).fetchone()
            now = utc_now()
            entry = ProjectMemoryEntry(row["memory_id"] if row else _id("mem"), wid, kind, title, content, source, path, sha,
                                       True, False, row["created_at"] if row else now, now).to_dict()
            self._db.execute("INSERT OR REPLACE INTO project_memory VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", tuple(entry.values()))
        return entry

    def record_memory(self, wid: str, data: Mapping) -> dict:
        if data.get("source_type", "user_decision") != "user_decision":
            raise ServiceError(400, "Only explicit user decisions can be recorded through this endpoint.")
        content = self._safe(_text(data.get("content", data.get("text")), "Memory content", limit=4000))
        title = self._safe(_text(data.get("title", "Project decision"), "Memory title", limit=200))
        rel = data.get("source_path")
        with self._changed:
            root = self._root(wid)
            digest = None
            if rel is not None:
                path = _path(root, rel)
                rel, digest = path.relative_to(root).as_posix(), _hash(_read(path))
                if digest is None:
                    raise ServiceError(400, "Memory source must be an existing workspace file.")
            if self._memory is not None:
                entry = self._memory.record_user_decision(wid, title, content, source_path=rel, workspace_root=root).to_dict()
            else:
                entry = self._store_memory(wid, "decision", title, content, "user_decision", rel, digest)
            self._memory_event(wid, {"operation": "upsert", "entry": entry})
            return entry

    def delete_memory(self, wid: str, mid: str | None) -> dict:
        with self._changed:
            self._workspace(wid)
            if self._memory is not None:
                count = int(self._memory.delete_entry(wid, mid)) if mid is not None else self._memory.clear_workspace_memory(wid)
            else:
                with self._db:
                    cursor = self._db.execute(
                        "DELETE FROM project_memory WHERE workspace_id=?" + (" AND memory_id=?" if mid is not None else ""),
                        (wid, mid) if mid is not None else (wid,),
                    )
                    count = cursor.rowcount
            if mid is not None and not count:
                raise ServiceError(404, "Project memory entry not found.")
            self._memory_event(wid, {"operation": "delete" if mid is not None else "clear", "memory_id": mid, "count": count})
            return {"deleted": count}

    def _message(self, run: _Run, role: str, content: str, *, usage: dict | None = None) -> dict:
        return ChatMessage(
            run.message_id if role == "assistant" else _id("message"), run.workspace_id, run.session_id, run.run_id,
            role, self._safe(content, run.api_key), run.request.client_message_id if role == "user" else None, usage, utc_now(),
        ).to_dict()

    def _store_message(self, run: _Run, message: dict, kind: str) -> None:
        self._db.execute("INSERT INTO studio_messages VALUES (?, ?, ?)", (message["message_id"], run.session_id, _json(message)))
        self._event(run.workspace_id, run.session_id, run.run_id, kind, {**message, "message": message})

    def _save_state(self, rid: str, state: dict) -> None:
        self._db.execute("UPDATE studio_runs SET state=? WHERE run_id=?", (_json(state), rid))

    def _save(self, run: _Run) -> None:
        self._save_state(run.run_id, run.state)

    def _run_event(self, run: _Run, kind: str, payload: dict) -> None:
        self._event(run.workspace_id, run.session_id, run.run_id, kind, payload)

    def _status_locked(self, run: _Run, status: str, **fields: Any) -> None:
        run.state["run"].update(status=status, **fields)
        self._save(run)
        self._db.execute("UPDATE studio_sessions SET updated_at=? WHERE session_id=?", (utc_now(), run.session_id))
        self._run_event(run, "run.status", run.state["run"])

    def _status(self, run: _Run, status: str, **fields: Any) -> None:
        with self._changed, self._db:
            self._status_locked(run, status, **fields)

    def submit_turn(self, sid: str, data: Mapping | SubmitTurnRequest) -> dict:
        data = data.to_dict() if isinstance(data, SubmitTurnRequest) else data
        message = _text(data.get("message"), "Message")
        client_id = _text(data.get("client_message_id"), "Client message ID", limit=200)
        mode, policy = data.get("mode", "auto"), data.get("approval_policy", "auto_safe")
        if mode not in ROUTING_MODES or policy not in APPROVAL_POLICIES:
            raise ServiceError(400, "Unknown routing mode or approval policy.")
        request = SubmitTurnRequest(client_id, message, mode, policy)
        with self._changed:
            session = self._session(sid)
            wid = session["workspace_id"]
            existing = self._db.execute("SELECT run_id FROM studio_runs WHERE session_id=? AND client_message_id=?", (sid, client_id)).fetchone()
            if existing is not None:
                return {"run_id": existing[0], "session_id": sid, "deduplicated": True}
            root = self._root(wid)
            self._take_writer(wid, root)
            try:
                rid, mid, now = _id("run"), _id("message"), utc_now()
                run = _Run(rid, sid, wid, root, request, mid, {
                    "run": {"run_id": rid, "session_id": sid, "workspace_id": wid, "status": "running",
                            "mode": mode, "approval_policy": policy, "verification_status": "not_run",
                            "started_at": now, "finished_at": None, "error": None,
                            "modified_files": [], "file_changes": 0},
                    "plan": None, "diffs": {}, "approvals": {}, "clarifications": {}, "verification": [], "active_agents": {},
                })
                run.provider_settings = json.loads(_json(self._settings))
                run.api_key = self._key(run.provider_settings)
                with self._db:
                    persisted = {**request.to_dict(), "message": self._safe(message, run.api_key)}
                    self._db.execute("INSERT INTO studio_runs VALUES (?, ?, ?, ?, ?)", (rid, sid, client_id, _json(persisted), _json(run.state)))
                    self._store_message(run, self._message(run, "user", message), "message.created")
                    self._status_locked(run, "running")
                self._active[sid] = run
                run.thread = threading.Thread(target=self._execute, args=(run,), name=rid, daemon=True)
                run.thread.start()
            except BaseException:
                self._active.pop(sid, None)
                self._release_writer(wid)
                raise
            return {"run_id": rid, "session_id": sid, "deduplicated": False}

    def _agent_locked(
        self, run: _Run, agent: str, status: str, label: str | None = None, *, role: str | None = None,
        parent_id: str | None = None, depth: int | None = None, kind: str | None = None,
        target_files: list[str] | tuple[str, ...] | None = None, current_action: str | None = None,
        summary: str | None = None,
    ) -> None:
        previous = run.state["active_agents"].get(agent, {})
        record = {**previous, "agent_id": agent, "id": agent, "role": role or previous.get("role") or agent.split(":")[0],
                  "status": status, "label": label or previous.get("label") or agent,
                  "updated_at": utc_now(), "run_id": run.run_id}
        extras = {"parent_id": parent_id, "depth": depth, "kind": kind,
                  "target_files": list(target_files) if target_files is not None else None,
                  "current_action": current_action, "summary": summary}
        record.update({key: value for key, value in extras.items() if value is not None})
        run.state["active_agents"][agent] = record
        self._save(run)
        self._run_event(run, "agent.status", record)

    def _agent(self, run: _Run, agent: str, status: str, label: str | None = None, **metadata: Any) -> None:
        with self._changed, self._db:
            self._agent_locked(run, agent, status, label, **metadata)

    def _boundary(self, run: _Run) -> None:
        with self._changed:
            if run.pause and not run.stop:
                previous = run.state["run"]["status"]
                previous = "running" if previous == "pausing" else previous
                current_agents = [a for a in run.state["active_agents"].values() if a["status"] == "active"]
                with self._db:
                    self._status_locked(run, "paused")
                    for agent in current_agents:
                        self._agent_locked(run, agent["agent_id"], "waiting", agent["label"])
                while run.pause and not run.stop:
                    self._changed.wait()
                if not run.stop:
                    with self._db:
                        self._status_locked(run, previous)
                        for agent in current_agents:
                            self._agent_locked(run, agent["agent_id"], "active", agent["label"])
            if run.stop:
                raise _StopRun

    def control(self, sid: str, action: object) -> dict:
        if action not in ("pause", "resume", "cancel"):
            raise ServiceError(400, "Run control must be pause, resume or cancel.")
        with self._changed:
            self._session(sid)
            run = self._active.get(sid)
            if run is None or run.state["run"]["status"] in _TERMINAL:
                raise ServiceError(409, "This session has no active run.")
            if action == "cancel":
                run.stop = "cancelled"
                run.cancel_event.set()
            elif action == "pause" and not run.pause:
                run.pause = True
                if not run.gate:
                    self._status(run, "pausing")
            elif action == "resume":
                run.pause = False
                if run.state["run"]["status"] == "pausing":
                    self._status(run, "running")
            self._changed.notify_all()
            return {"action": action, **run.state["run"]}

    def _workspace_hash(self, root: Path, paths: tuple[str, ...]) -> str:
        return sha256_hex(_json(self._file_hashes(root, paths)))

    @staticmethod
    def _file_hashes(root: Path, paths: tuple[str, ...]) -> dict[str, str | None]:
        return {rel: _hash(_read(_path(root, rel))) for rel in sorted(set(paths))}

    def _check_approved_bytes(self, run: _Run, paths: tuple[str, ...]) -> None:
        for path in paths:
            key = os.path.normcase(path)
            if key not in run.approved_files:
                continue
            known = run.touched.get(path)
            expected = known[1] if known is not None else run.approved_files[key]
            if _hash(_read(_path(run.root, path))) != expected:
                raise ServiceError(409, "Approved file bytes changed before execution.", "stale_approval")

    def _plan(self, run: _Run, tasks: tuple[PlanTaskItem, ...], *, approved: bool = False) -> dict:
        prev = run.state["plan"]
        workspace_state_hash = self._workspace_hash(run.root, tuple(rel for task in tasks for rel in task.target_files))
        goal = self._safe(run.request.message, run.api_key)
        authorized = [{key: value for key, value in task.to_dict().items() if key not in {
            "status", "verification_status", "verification_detail",
        }} for task in tasks]
        plan_hash = sha256_hex(_json({"goal": goal, "tasks": authorized}))
        return PlanSnapshot(prev["plan_id"] if prev else _id("plan"), goal, tasks, plan_hash,
                            workspace_state_hash, (prev["revision"] + 1) if prev else 1, approved).to_dict()

    def _publish_plan(self, run: _Run, plan: dict) -> None:
        with self._changed, self._db:
            run.state["plan"] = plan
            self._save(run)
            self._run_event(run, "plan.updated", {**plan, "plan": plan})

    def _clean_paths(self, root: Path, paths: object) -> tuple[str, ...]:
        if not isinstance(paths, (tuple, list)) or len(paths) > 40:
            raise ServiceError(400, "Expected a bounded array of workspace paths.")
        result: dict[str, str] = {}
        for raw in paths:
            rel = _path(root, raw).relative_to(root).as_posix()
            result.setdefault(os.path.normcase(rel), rel)
        return tuple(result.values())

    def _plan_tasks(self, run: _Run, steps: object) -> tuple[PlanTaskItem, ...]:
        if not isinstance(steps, (list, tuple)) or not 1 <= len(steps) <= 40:
            raise ServiceError(400, "A plan must have 1–40 tasks.")
        tasks = []
        seen: set[str] = set()
        for index, step in enumerate(steps, 1):
            if not isinstance(step, Mapping):
                raise ServiceError(400, "Plan tasks must be objects.")
            task_id = _text(step.get("task_id", step.get("id", f"step-{index}")), "Task ID", limit=100)
            if task_id in seen:
                raise ServiceError(400, "Plan task IDs must be unique.")
            seen.add(task_id)
            title = self._safe(_text(step.get("title"), "Task title", limit=500), run.api_key)
            paths = self._clean_paths(run.root, step.get("target_files", step.get("files", ())))
            description = self._safe(str(step.get("description") or "")[:1500], run.api_key)
            dependencies = step.get("depends_on", ())
            criteria = step.get("acceptance_criteria", ())
            if not isinstance(dependencies, (tuple, list)) or not isinstance(criteria, (tuple, list)):
                raise ServiceError(400, "Plan dependencies and acceptance criteria must be arrays.")
            tasks.append(PlanTaskItem(task_id, title, description, paths, tuple(dependencies),
                                      tuple(self._safe(_text(c, "Acceptance criterion", limit=500), run.api_key) for c in criteria),
                                      "pending", "not_run", None))
        return tuple(tasks)

    def _waiting(self, run: _Run, gate: dict, status: str, kind: str) -> object:
        self._boundary(run)
        with self._changed:
            run.gate = gate
            active = [a for a in run.state["active_agents"].values() if a["status"] == "active"]
            with self._db:
                self._run_event(run, kind, gate["record"])
                self._status_locked(run, status)
                for agent in active:
                    self._agent_locked(run, agent["agent_id"], "waiting", agent["label"])
            deadline = time.monotonic() + 300
            try:
                while gate["record"]["status"] == "pending" and not run.stop:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        run.stop = "interaction_timeout"
                        break
                    self._changed.wait(remaining)
                if run.stop:
                    raise _StopRun
                with self._db:
                    self._status_locked(run, "running")
                    for agent in active:
                        self._agent_locked(run, agent["agent_id"], "active", agent["label"])
                result = gate.get("result")
            finally:
                run.gate = None
        self._boundary(run)
        return result

    def _approval(self, run: _Run, kind: str, files: tuple[str, ...], summary: str, *, command: str | None = None) -> None:
        plan = run.state["plan"]
        record = ApprovalRequestRecord(
            _id("approval"), run.workspace_id, run.session_id, run.run_id, kind, summary, tuple(files), command,
            plan["plan_hash"] if plan else None, self._workspace_hash(run.root, files), "pending", None, utc_now(), None,
        ).to_dict()
        run.state["approvals"][record["approval_id"]] = record
        result = self._waiting(run, {"type": "approval", "record": record}, "waiting_approval", "approval.requested")
        if result != "approve":
            run.stop = "approval_rejected"
            raise _StopRun

    def resolve_approval(self, sid: str, aid: str, data: Mapping) -> dict:
        decision = data.get("decision")
        if decision not in ("approve", "reject"):
            raise ServiceError(400, "Decision must be approve or reject.")
        with self._changed:
            self._session(sid)
            run = self._active.get(sid)
            gate = run.gate if run else None
            record = gate["record"] if gate and gate["type"] == "approval" else None
            if not record or record["approval_id"] != aid or record["status"] != "pending" or run.stop:
                raise ServiceError(409, "Approval is not pending for this run.")
            if data.get("plan_hash", record["plan_hash"]) != record["plan_hash"] or data.get(
                "workspace_state_hash", record["workspace_state_hash"],
            ) != record["workspace_state_hash"]:
                raise ServiceError(409, "Approval does not match the reviewed plan or workspace bytes.")
            updated = data.get("updated_plan")
            if updated is not None and (not isinstance(updated, Mapping) or record["target_type"] != "plan" or decision != "approve"):
                raise ServiceError(400, "Only an approved plan can be edited in this decision.")
            files = tuple(record["target_files"])
            fingerprints = {}
            stale = False
            if decision == "approve":
                try:
                    fingerprints = self._file_hashes(run.root, files)
                    stale = sha256_hex(_json(fingerprints)) != record["workspace_state_hash"]
                except (ServiceError, OSError):
                    stale = True
            next_plan = None
            if decision == "approve" and not stale and record["target_type"] == "plan":
                if updated is not None:
                    tasks = self._plan_tasks(run, updated.get("tasks", updated.get("steps")))
                    files = self._clean_paths(run.root, [p for task in tasks for p in task.target_files])
                    next_plan = self._plan(run, tasks, approved=True)
                    fingerprints = self._file_hashes(run.root, files)
                    run.targets = files
                    run.scope = {os.path.normcase(p) for p in files}
                else:
                    next_plan = {**run.state["plan"], "approved": True}
            if decision == "approve" and not stale:
                run.approved_files.update({os.path.normcase(p): digest for p, digest in fingerprints.items()})
            if decision == "approve" and not stale and record["target_type"] == "scope_expansion":
                run.scope.update(os.path.normcase(p) for p in files)
                run.targets = self._clean_paths(run.root, [*run.targets, *files])
            with self._db:
                if next_plan is not None:
                    run.state["plan"] = next_plan
                    self._run_event(run, "plan.updated", {**next_plan, "plan": next_plan})
                record.update(status="stale" if stale else ("approved" if decision == "approve" else "rejected"),
                              decided_by="user", decided_at=utc_now())
                gate["result"] = "reject" if stale else decision
                self._save(run)
                self._run_event(run, "approval.resolved", {**record, "decision": gate["result"]})
            if stale:
                raise ServiceError(409, "Workspace bytes changed after approval was requested.", "stale_approval")
            return dict(record)

    def _ask(self, run: _Run, question: str, options: list[str] | None = None) -> str:
        identifier = _id("clarification")
        record = {"clarification_id": identifier, "workspace_id": run.workspace_id, "session_id": run.session_id,
                  "run_id": run.run_id, "question": self._safe(question[:2000], run.api_key),
                  "options": [self._safe(v[:500], run.api_key) for v in (options or [])[:20]],
                  "status": "pending", "created_at": utc_now(), "answers": None, "resolved_at": None}
        run.state["clarifications"][identifier] = record
        return str(self._waiting(run, {"type": "clarification", "record": record},
                                 "waiting_clarification", "clarification.requested"))

    def resolve_clarification(self, sid: str, data: Mapping) -> dict:
        answers = data.get("answers", data.get("answer"))
        if isinstance(answers, str):
            answer = _text(answers, "Clarification", limit=4000)
        elif isinstance(answers, (list, dict)) and answers:
            values = list(answers.values()) if isinstance(answers, dict) else answers
            if len(values) > 20 or not all(isinstance(item, str) and item.strip() for item in values):
                raise ServiceError(400, "Clarification must contain non-empty text answers.")
            answer = _text("\n".join(values), "Clarification", limit=4000)
        else:
            raise ServiceError(400, "Clarification answers are required.")
        with self._changed, self._db:
            self._session(sid)
            run = self._active.get(sid)
            gate = run.gate if run else None
            record = gate["record"] if gate and gate["type"] == "clarification" else None
            if not record or record["status"] != "pending" or run.stop or data.get(
                "clarification_id", record["clarification_id"],
            ) != record["clarification_id"]:
                raise ServiceError(409, "Clarification is not pending for this run.")
            record.update(status="resolved", answers=self._safe(answer, run.api_key), resolved_at=utc_now())
            gate["result"] = answer
            self._save(run)
            self._run_event(run, "clarification.resolved", record)
            return dict(record)

    def _accepted_text(self, run: _Run) -> str:
        answers = [c["answers"] for c in run.state["clarifications"].values() if c["status"] == "resolved"]
        return "\n".join([run.request.message, *answers])

    def _rationale(self, run: _Run, text: str) -> None:
        with self._changed, self._db:
            self._run_event(run, "step.rationale", {"summary": text, "text": text, "agent_id": "orchestrator"})

    def _context(self, run: _Run) -> str:
        with self._changed:
            rows = self._db.execute(
                """SELECT body FROM studio_messages WHERE session_id=? AND json_extract(body, '$.run_id')<>?
                   ORDER BY rowid DESC LIMIT 8""", (run.session_id, run.run_id),
            ).fetchall()
            messages = [json.loads(row[0]) for row in reversed(rows)]
            memory = [e for e in self._memory_rows(run.workspace_id, run.root) if e["verified"] and not e["stale"]]
        if not messages and not memory:
            return ""
        return "\n\nContext from prior turns and this workspace (not authorization for new edits):\n" + _json({
            "recent_chat": [{"role": msg["role"], "content": msg["content"][-800:]} for msg in messages],
            "project_memory": [{"title": e["title"], "content": e["content"][:480]} for e in memory[:5]],
        })

    def _delta(self, run: _Run, agent: str, fragment: str) -> None:
        if not fragment:
            return
        fragment = self._safe(fragment, run.api_key)
        with self._changed, self._db:
            self._run_event(run, "message.delta", {"message_id": run.message_id, "agent_id": agent,
                                                    "delta": fragment, "text": fragment})

    def _tool_start(self, run: _Run, agent: str, name: str, rel: str | None = None) -> None:
        with self._changed, self._db:
            tool_id = _id("call")
            run.tools.setdefault((agent, name), []).append(tool_id)
            self._run_event(run, "tool.started", {"tool_call_id": tool_id, "tool": name, "name": name,
                                                  "agent_id": agent, "path": rel})

    def _tool_end(self, run: _Run, agent: str, name: str, ok: bool, code: str | None) -> None:
        with self._changed, self._db:
            starts = run.tools.get((agent, name))
            if not starts:
                self._tool_start(run, agent, name)
                starts = run.tools[(agent, name)]
            self._run_event(run, "tool.completed", {"tool_call_id": starts.pop(), "tool": name, "name": name,
                                                    "agent_id": agent, "ok": ok, "error_code": code})

    def _before_tool(self, run: _Run, name: str, args: dict, ctx: ToolContext) -> dict | None:
        self._boundary(run)
        agent = f"worker:{run.dispatch}" if ctx.allowed_paths is not None else "orchestrator"
        path = args.get("path")
        canonical = None
        try:
            if path is not None:
                item = _path(run.root, path, allow_root=name in {"list_files", "search_code", "code_intel"})
                canonical = item.relative_to(run.root).as_posix()
            self._tool_start(run, agent, name, canonical)
            if name == "checkpoint":
                raise ServiceError(403, "Only the desktop runtime can create or restore checkpoints.")
            if name == "update_plan":
                tasks = self._plan_tasks(run, args["steps"])
                previous = run.state["plan"]
                approved = bool(previous and previous["approved"]) and all(
                    os.path.normcase(p) in run.scope for task in tasks for p in task.target_files
                )
                self._publish_plan(run, self._plan(run, tasks, approved=approved))
        except (ServiceError, OSError, ValueError):
            return err_result("Desktop runtime rejected an unsafe path or unavailable control action.", error_code="DESKTOP_SCOPE_BLOCKED")
        return None

    def _runner_event(self, run: _Run, event: str, data: dict) -> None:
        dispatch = data.get("dispatch_index", 0)
        agent = f"worker:{dispatch}"
        metadata = {"parent_id": "orchestrator", "depth": 1, "kind": "worker", "target_files": data.get("target_files")}
        if event == "worker_started":
            run.dispatch = dispatch
            self._agent(run, "orchestrator", "waiting", "Planner")
            self._agent(run, agent, "active", "Local worker", **metadata)
        elif event == "worker_finished":
            status = {"done": "completed", "cancelled": "cancelled"}.get(data.get("status"), "failed")
            if metadata["target_files"] is None and agent not in run.state["active_agents"]:
                metadata["target_files"] = data.get("modified_files", [])
            self._agent(run, agent, status, "Local worker", **metadata)
            self._agent(run, "orchestrator", "active", "Planner")
        elif event in {"worker_tool", "orchestrator_tool"}:
            self._tool_end(run, agent if event == "worker_tool" else "orchestrator", data["tool"], data["ok"], data.get("error_code"))

    def _guard_dispatch(self, run: _Run, packet: Mapping) -> None:
        self._boundary(run)
        files = self._clean_paths(run.root, packet.get("target_files"))
        outside = tuple(p for p in files if os.path.normcase(p) not in run.scope)
        if outside:
            if run.request.approval_policy == "autopilot":
                raise ServiceError(403, "Autopilot cannot expand the authorized file scope.")
            self._approval(run, "scope_expansion", outside, "Allow the worker to change files outside the current plan?")
        if packet.get("allow_delete") is True and not run.delete_only:
            raise ServiceError(403, "Deletion requires an explicit exact-file user request.")
        self._check_approved_bytes(run, files)

    def _render_diff(self, rel: str, phase: str, before: bytes | None, after: bytes | None, *,
                     expected_sha: str | None = None, change_type: str | None = None) -> dict:
        patch = None
        if b"\x00" not in (before or b"") and b"\x00" not in (after or b""):
            if len(before or b"") + len(after or b"") <= 256_000:
                left = (before or b"").decode("utf-8", errors="replace").splitlines(keepends=True)
                right = (after or b"").decode("utf-8", errors="replace").splitlines(keepends=True)
                patch = self._safe("".join(unified_diff(left, right, "/dev/null" if before is None else f"a/{rel}",
                                                        "/dev/null" if after is None else f"b/{rel}"))[:16_000])
        kind = change_type or ("added" if before is None else ("deleted" if after is None else "modified"))
        return FileDiffRecord(rel, phase, kind, patch, _hash(before),
                              expected_sha if phase == "proposed" else _hash(after), phase == "verified").to_dict()

    def _diff(self, wid: str, sid: str, rid: str, state: dict, record: dict) -> None:
        if state["diffs"].get(record["path"]) != record:
            state["diffs"][record["path"]] = record
            self._save_state(rid, state)
            self._event(wid, sid, rid, "file.diff.updated", {**record, "diff": record})

    def _checkpoint(self, run: _Run, label: str) -> str:
        checkpoint = _id("checkpoint")
        self._db.execute("INSERT INTO studio_checkpoints VALUES (?, ?, ?, ?, ?, NULL)",
                         (checkpoint, run.session_id, run.run_id, label, utc_now()))
        return checkpoint

    def _known_post(self, wid: str, path: str) -> sqlite3.Row | None:
        collation = " COLLATE NOCASE" if os.name == "nt" else ""
        return self._db.execute("""SELECT m.ordinal, m.checkpoint_id, m.after_sha, m.phase, c.run_id
            FROM studio_mutations m JOIN studio_checkpoints c USING(checkpoint_id)
            JOIN studio_sessions s USING(session_id) WHERE s.workspace_id=? AND m.path=?""" + collation +
            " AND m.phase IN ('written','user_modified') ORDER BY m.ordinal DESC LIMIT 1", (wid, path)).fetchone()

    def _simulate_tool(self, name: str, args: dict, rel: str, before: bytes | None) -> tuple[dict, bytes | None]:
        staged = self.scratch_dir / _id("preimage")
        staged.mkdir(parents=True, mode=0o700)
        try:
            target = _path(staged, rel)
            if before is not None:
                atomic_write_bytes(target, before)
            context = ToolContext(staged, allowed_paths=(rel,), allowed_commands=(), scratch_dir=staged)
            result = ALL_TOOLS[name].handler({**args, "path": rel}, context)
            return result, _read(target) if result.get("ok") else before
        finally:
            shutil.rmtree(staged)

    def _apply_mutation(self, run: _Run, name: str, handler: Callable, args: dict, ctx: ToolContext) -> dict:
        self._boundary(run)
        target = _path(run.root, args["path"])
        rel = target.relative_to(run.root).as_posix()
        if os.path.normcase(rel) not in run.scope or os.path.normcase(rel) not in {os.path.normcase(p) for p in (ctx.allowed_paths or ())}:
            return err_result("The mutation is outside the approved exact-file fence.", error_code="DESKTOP_SCOPE_BLOCKED")
        self._check_approved_bytes(run, (rel,))
        if (name == "delete_file") != run.delete_only:
            return err_result("The mutation does not match the user's requested operation.", error_code="DESKTOP_SCOPE_BLOCKED")
        before = _read(target)
        previous_sha = _hash(before)
        if rel in run.touched and run.touched[rel][1] != previous_sha:
            return err_result("This file was modified outside the runtime.", error_code="DESKTOP_USER_MODIFIED")
        projected, after = self._simulate_tool(name, args, rel, before)
        if not projected.get("ok") or before == after:
            return projected
        with self._changed:
            known = self._known_post(run.workspace_id, rel)
        owned = known is not None and known["phase"] == "written" and known["after_sha"] == previous_sha
        gate = "delete" if after is None else ("overwrite" if before is not None and not owned else None)
        if gate is not None and (rel, previous_sha, gate) not in run.permitted:
            self._approval(run, gate, (rel,), f"Allow {gate} for the current bytes of {rel}?")
            run.permitted.add((rel, previous_sha, gate))
        self._boundary(run)
        if before != _read(_path(run.root, rel)):
            return err_result("The target changed before it could be journaled.", error_code="DESKTOP_USER_MODIFIED")
        first_before = run.touched[rel][0] if rel in run.touched else before
        with self._changed, self._db:
            created = run.checkpoint_id is None
            if created:
                run.checkpoint_id = self._checkpoint(run, "Before workspace changes")
            ordinal = self._db.execute("INSERT INTO studio_mutations VALUES (NULL, ?, ?, ?, ?, 'prepared')",
                                       (run.checkpoint_id, rel, before, _hash(after))).lastrowid
            if created:
                row = self._db.execute("SELECT * FROM studio_checkpoints WHERE checkpoint_id=?", (run.checkpoint_id,)).fetchone()
                self._run_event(run, "checkpoint.created", self._checkpoint_record(row))
            self._diff(run.workspace_id, run.session_id, run.run_id, run.state,
                       self._render_diff(rel, "proposed", first_before, after, expected_sha=_hash(after)))
        # The preimage and predicted digest are durable before the v2 handler runs.
        try:
            self._boundary(run)
            if before != _read(_path(run.root, rel)):
                return err_result("The target changed after it was journaled.", error_code="DESKTOP_USER_MODIFIED")
            result = handler(args, ctx)
        finally:
            try:
                actual = _read(_path(run.root, rel))
                phase = "written" if actual == after else "unchanged" if actual == before else "user_modified"
            except (OSError, ServiceError):
                phase, actual = "user_modified", None
            with self._changed, self._db:
                self._db.execute("UPDATE studio_mutations SET phase=? WHERE ordinal=?", (phase, ordinal))
                if phase != "unchanged":
                    run.touched[rel] = first_before, _hash(after)
                    self._diff(run.workspace_id, run.session_id, run.run_id, run.state,
                               self._render_diff(rel, phase, first_before, actual))
                else:
                    old = run.state["diffs"].pop(rel, None)
                    if old:
                        if rel in run.touched:
                            self._diff(run.workspace_id, run.session_id, run.run_id, run.state,
                                       self._render_diff(rel, "written", first_before, actual))
                        else:
                            self._save(run)
                            self._run_event(run, "file.diff.updated", self._render_diff(rel, "conflict", first_before, actual, change_type="not_written"))
        if phase != "written":
            return err_result("Actual target bytes did not match the pre-write journal.", error_code="DESKTOP_WRITE_UNCONFIRMED") if result.get("ok") else result
        return result

    def _settle_diffs(self, run: _Run, *, verify: bool = False) -> tuple[list[str], bool]:
        files = []
        conflict = False
        with self._changed, self._db:
            for rel, (before, owned) in run.touched.items():
                try:
                    actual = _read(_path(run.root, rel))
                    changed = _hash(actual) != owned
                except (OSError, ServiceError):
                    actual, changed = before, True
                current = run.state["diffs"].get(rel, {})
                if changed or current.get("state") == "user_modified":
                    conflict = True
                    known = self._known_post(run.workspace_id, rel)
                    if known is not None and known["run_id"] == run.run_id:
                        self._db.execute("UPDATE studio_mutations SET phase='user_modified' WHERE ordinal=?", (known["ordinal"],))
                    self._diff(run.workspace_id, run.session_id, run.run_id, run.state,
                               self._render_diff(rel, "user_modified", before, actual))
                elif before != actual:
                    files.append(rel)
                    self._diff(run.workspace_id, run.session_id, run.run_id, run.state,
                               self._render_diff(rel, "verified" if verify else "written", before, actual))
        return sorted(files), conflict

    def _rewind_worker(self, run: _Run, since: int) -> None:
        with self._changed, self._db:
            rows = self._db.execute("SELECT * FROM studio_mutations WHERE checkpoint_id=? AND ordinal>? ORDER BY ordinal",
                                    (run.checkpoint_id, since)).fetchall()
            before_by_path = {}
            for row in rows:
                before_by_path.setdefault(row["path"], row["before_bytes"])
            for rel, before in before_by_path.items():
                actual = _read(_path(run.root, rel))
                if actual == before and rel in run.touched:
                    initial = run.touched[rel][0]
                    run.touched[rel] = initial, _hash(actual)
                    self._db.execute("UPDATE studio_mutations SET phase='restored' WHERE checkpoint_id=? AND path=? AND ordinal>?",
                                     (run.checkpoint_id, rel, since))
                    self._diff(run.workspace_id, run.session_id, run.run_id, run.state,
                               self._render_diff(rel, "conflict" if initial == actual else "written", initial, actual,
                                                 change_type="reverted" if initial == actual else None))

    def _refresh_closed_diffs(self, wid: str, sid: str, state: dict) -> None:
        try:
            root = self._root(wid)
        except (OSError, ServiceError):
            return
        rid = state["run"]["run_id"]
        for path, diff in list(state["diffs"].items()):
            if diff["state"] not in {"written", "verified"} or diff["change_type"] == "restored":
                continue
            known = self._known_post(wid, path)
            if not known or known["run_id"] != rid:
                continue
            try:
                digest = _hash(_read(_path(root, path)))
                changed = digest != diff["post_sha256"]
            except (OSError, ServiceError):
                digest, changed = None, True
            if changed:
                self._db.execute("UPDATE studio_mutations SET phase='user_modified' WHERE ordinal=?", (known["ordinal"],))
                self._diff(wid, sid, rid, state, {**diff, "state": "user_modified", "verified": False,
                                                "unified_diff": None, "post_sha256": digest})

    def _reconcile(self, wid: str | None = None) -> None:
        scope = " AND s.workspace_id=?" if wid is not None else ""
        with self._db:
            rows = self._db.execute("""SELECT r.run_id, r.session_id, r.state, s.workspace_id
                FROM studio_runs r JOIN studio_sessions s USING(session_id)
                WHERE (json_extract(r.state, '$.run.status') NOT IN
                    ('verified','already_verified','completed','cancelled','failed','failed_provider')
                    OR EXISTS (SELECT 1 FROM studio_checkpoints c JOIN studio_mutations m USING(checkpoint_id)
                               WHERE c.run_id=r.run_id AND m.phase='prepared'))""" + scope,
                (wid,) if wid is not None else (),
            ).fetchall()
            for row in rows:
                rid, sid, workspace = row["run_id"], row["session_id"], row["workspace_id"]
                state = json.loads(row["state"])
                run = state["run"]
                try:
                    root = self._root(workspace)
                except (OSError, ServiceError):
                    root = None
                if root is not None:
                    pending = self._db.execute("""SELECT m.* FROM studio_mutations m JOIN studio_checkpoints c USING(checkpoint_id)
                        WHERE c.run_id=? AND m.phase='prepared' ORDER BY ordinal""", (rid,)).fetchall()
                    for entry in pending:
                        rel, before = entry["path"], entry["before_bytes"]
                        try:
                            disk = _read(_path(root, rel))
                            phase = "unchanged" if disk == before else "written" if _hash(disk) == entry["after_sha"] else "user_modified"
                        except (OSError, ServiceError):
                            disk, phase = None, "user_modified"
                        self._db.execute("UPDATE studio_mutations SET phase=? WHERE ordinal=?", (phase, entry["ordinal"]))
                        if phase == "unchanged":
                            existing = state["diffs"].get(rel, {})
                            if existing.get("state") == "proposed":
                                self._diff(workspace, sid, rid, state, self._render_diff(rel, "conflict", before, disk, change_type="not_written"))
                        else:
                            self._diff(workspace, sid, rid, state, self._render_diff(rel, phase, before, disk))
                if run["status"] not in _TERMINAL:
                    now = utc_now()
                    for key, event in (("approvals", "approval.resolved"), ("clarifications", "clarification.resolved")):
                        for record in state[key].values():
                            if record["status"] == "pending":
                                record["status"] = "interrupted"
                                self._event(workspace, sid, rid, event, record)
                    for agent in state["active_agents"].values():
                        if agent["status"] in {"waiting", "active"}:
                            agent.update(status="failed", updated_at=now)
                            self._event(workspace, sid, rid, "agent.status", agent)
                    files = [rel for rel, diff in state["diffs"].items() if diff["state"] == "written"]
                    run.update(status="failed", verification_status="verification_unavailable", finished_at=now,
                               error="The previous desktop process stopped before the run finished. Changes were not replayed.",
                               modified_files=files, file_changes=len(files))
                    self._save_state(rid, state)
                    self._event(workspace, sid, rid, "run.status", run)

    def rollback(self, sid: str, checkpoint_id: object) -> dict:
        cid = _text(checkpoint_id, "Checkpoint ID", limit=100)
        with self._changed:
            session = self._session(sid)
            wid = session["workspace_id"]
            root = self._root(wid)
            checkpoint = self._db.execute("SELECT * FROM studio_checkpoints WHERE session_id=? AND checkpoint_id=?", (sid, cid)).fetchone()
            if checkpoint is None:
                raise ServiceError(404, "Checkpoint not found in this session.")
            if checkpoint["restored_at"]:
                return {"checkpoint_id": cid, "status": "restored", "restored_files": []}
            self._take_writer(wid, root)
            try:
                return self._rollback_locked(root, wid, sid, checkpoint)
            finally:
                self._release_writer(wid)

    def _rollback_locked(self, root: Path, wid: str, sid: str, checkpoint: sqlite3.Row) -> dict:
        cid, rid = checkpoint["checkpoint_id"], checkpoint["run_id"]
        rows = self._db.execute("SELECT * FROM studio_mutations WHERE checkpoint_id=? ORDER BY ordinal", (cid,)).fetchall()
        original = {}
        for row in rows:
            original.setdefault(row["path"], row["before_bytes"])
        reverse = []
        for rel, before in original.items():
            target = _path(root, rel)
            actual = _read(target)
            if actual == before:
                continue
            known = self._known_post(wid, rel)
            if not known or known["checkpoint_id"] != cid or known["phase"] != "written" or known["after_sha"] != _hash(actual):
                raise ServiceError(409, "Rollback would overwrite a user edit or a newer run. No files were restored.", "user_modified")
            reverse.append((rel, target, actual, before))
        undo_id = _id("checkpoint") if reverse else None
        state = json.loads(self._db.execute("SELECT state FROM studio_runs WHERE run_id=?", (rid,)).fetchone()[0])
        journaled = []
        with self._db:
            if undo_id:
                self._db.execute("INSERT INTO studio_checkpoints VALUES (?, ?, ?, ?, ?, NULL)",
                                 (undo_id, sid, rid, "Before checkpoint restore", utc_now()))
                for rel, target, current, previous in reverse:
                    ordinal = self._db.execute("INSERT INTO studio_mutations VALUES (NULL, ?, ?, ?, ?, 'prepared')",
                                               (undo_id, rel, current, _hash(previous))).lastrowid
                    journaled.append((ordinal, rel, target, current, previous))
                self._event(wid, sid, rid, "checkpoint.created", {"checkpoint_id": undo_id, "label": "Before checkpoint restore",
                                                                 "files": [v[0] for v in reverse]})
        restored: list[str] = []
        for ordinal, rel, target, current, previous in journaled:
            if _read(_path(root, rel)) != current:
                self._reconcile(wid)
                raise ServiceError(409, "The workspace changed during rollback. Check the recovery checkpoint.", "user_modified")
            try:
                if previous is None:
                    target.unlink()
                else:
                    atomic_write_bytes(target, previous)
                if _read(_path(root, rel)) != previous:
                    raise OSError("Restore not confirmed")
            except OSError:
                self._reconcile(wid)
                raise ServiceError(409, "Rollback was interrupted. Check the recovery checkpoint.", "rollback_conflict") from None
            with self._db:
                self._db.execute("UPDATE studio_mutations SET phase='written' WHERE ordinal=?", (ordinal,))
                self._diff(wid, sid, rid, state, self._render_diff(rel, "written", current, previous, change_type="restored"))
            restored.append(rel)
        with self._db:
            self._db.execute("UPDATE studio_checkpoints SET restored_at=? WHERE checkpoint_id=?", (utc_now(), cid))
            payload = {"checkpoint_id": cid, "status": "restored", "restored_files": restored, "rollback_checkpoint_id": undo_id}
            self._event(wid, sid, rid, "checkpoint.restored", payload)
        return payload

    def _web_checks(self, run: _Run, paths: tuple[str, ...], message: str) -> list[VerificationCheckRecord]:
        static = _StaticWebVerifier().verify(run.root, paths, message)
        if static.status == "verified_failed":
            return [static]
        adapter = _module("web_verifier")
        browser_cls = getattr(adapter, "WebBehavioralVerifier", None)
        entries = [p for p in paths if Path(p).suffix.lower() in {".html", ".htm"}]
        if browser_cls is None or not entries:
            return [static]
        expected, literal = _expected_text(message)
        derived = adapter.derive_web_spec_from_prompt(message, entries[0])
        if not (expected or derived.require_persistence or derived.require_filter or derived.expected_text):
            return [static]
        if _INTERACTIVE.search(message) and not (derived.require_persistence or derived.require_filter):
            return [_check("web_behavior", "verification_unavailable", "No independent oracle covers the requested interaction.", paths)]
        stage = self.scratch_dir / _id("web")
        stage.mkdir(parents=True, mode=0o700)
        staged: dict[str, str] = {}
        total = 0
        try:
            for rel, source, is_dir in self._walk(run.root):
                if is_dir or source.suffix.lower() not in _MIME:
                    continue
                blob = _read(source)
                if blob is None:
                    continue
                total += len(blob)
                if total > 24 * 1024 * 1024 or len(staged) >= 300:
                    return [static] if static.status == "verified_passed" else [
                        _check("web_behavior", "verification_unavailable", "Public web assets exceed verifier staging limits.", paths)]
                staged[rel] = _hash(blob)
                atomic_write_bytes(_path(stage, rel), blob)
            checks = []
            browser = browser_cls(stage)
            for rel in entries:
                spec = adapter.WebBehaviorSpec(entry_html=rel, expected_text=(expected if literal else ("hello world", "hello, world", "hello-world")) if expected else None)
                result = browser.verify(rel, message, spec=spec)
                checks.append(replace(result, artifacts=(rel,)))
                self._boundary(run)
            if any(_hash(_read(_path(run.root, rel))) != digest for rel, digest in staged.items()):
                return [_check("web_behavior", "verified_failed", "A public web asset changed during browser verification.", paths)]
            if all(check.status == "verification_unavailable" for check in checks) and static.status == "verified_passed":
                return [static]
            return checks
        finally:
            shutil.rmtree(stage)

    def _custom_checks(self, verifier: Any, run: _Run, paths: tuple[str, ...], message: str) -> list[VerificationCheckRecord]:
        verify = getattr(verifier, "verify", verifier)
        results = verify(run.root, paths, message)
        if isinstance(results, (VerificationCheckRecord, Mapping)):
            results = [results]
        return [r if isinstance(r, VerificationCheckRecord) else VerificationCheckRecord.from_dict(r) for r in results]

    def _verify(self, run: _Run, paths: tuple[str, ...]) -> tuple[str, list[dict]]:
        self._boundary(run)
        message = self._accepted_text(run)
        checks: list[VerificationCheckRecord] = []
        try:
            before = {rel: _read(_path(run.root, rel)) for rel in paths}
            if run.delete_only and before:
                passed = all(data is None for data in before.values())
                status = "verified_passed" if passed else "verified_failed"
                check = _check("file_absence", status, "Requested target files are absent." if passed else
                               "One or more requested files are still present.", paths)
                return status, [check.to_dict()]
            missing = tuple(rel for rel, content in before.items() if not content)
            if missing:
                checks.append(_check("artifact", "verified_failed", "Required workspace artifacts are missing or empty.", missing))
            web = tuple(rel for rel in paths if Path(rel).suffix.lower() in _WEB)
            python = tuple(rel for rel in paths if Path(rel).suffix.lower() == ".py")
            if web and not missing:
                checks.extend(self._custom_checks(self._web_verifier, run, web, message) if self._web_verifier else self._web_checks(run, web, message))
            if python and not missing:
                if self._python_verifier is not None:
                    checks.extend(self._custom_checks(self._python_verifier, run, python, message))
                else:
                    result = self._docker_python.verify(run.root, python, message,
                                                        preimages={rel: before[0] for rel, before in run.touched.items()})
                    checks.extend([result] if isinstance(result, VerificationCheckRecord) else result)
            other = tuple(rel for rel in paths if rel not in (*web, *python))
            if other and not missing:
                expected, literal = _expected_text(message)
                if expected and len(paths) == 1:
                    content = before[other[0]].decode("utf-8-sig", errors="replace")
                    matched = _matches_text(content, expected, literal)
                    checks.append(_check("file_content", "verified_passed" if matched else "verified_failed",
                                         "The requested file text matched." if matched else "The expected text was not present.", other))
                else:
                    checks.append(_check("file_content", "verification_unavailable", "No independent check covers these file formats.", other))
            if not paths:
                checks.append(_check("artifact", "verified_failed", "No target artifacts were identified for verification.", ()))
            if any(_read(_path(run.root, rel)) != data for rel, data in before.items()):
                checks.append(_check("artifact", "verified_failed", "A required artifact changed during verification.", paths))
        except (ServiceError, OSError, TypeError, ValueError):
            checks.append(_check("artifact", "verification_unavailable", "Could not safely read or verify the workspace.", paths))
        except Exception:
            checks.append(_check("artifact", "verification_unavailable", "The independent verifier was not available.", paths))
        statuses = [check.status for check in checks]
        if "verified_failed" in statuses:
            status = "verified_failed"
        elif "verification_unavailable" in statuses or "verified_passed" not in statuses:
            status = "verification_unavailable"
        else:
            status = "verified_passed"
        return status, [self._public_check(check, run) for check in checks]

    def _public_check(self, check: VerificationCheckRecord, run: _Run) -> dict:
        def redact(value: Any) -> Any:
            if isinstance(value, str):
                return self._safe(value, run.api_key)
            if isinstance(value, dict):
                return {key: redact(item) for key, item in value.items()}
            if isinstance(value, list):
                return [redact(item) for item in value]
            return value
        return redact(check.to_dict())

    def _verification(self, run: _Run, status: str, checks: list[dict]) -> None:
        with self._changed, self._db:
            run.state["verification"] = checks
            run.state["run"]["verification_status"] = status
            self._save(run)
            self._run_event(run, "verification.updated", {"status": status, "verification_status": status, "checks": checks})

    def _promote(self, run: _Run, checks: list[dict], files: list[str]) -> None:
        for rel in files[:12]:
            digest = run.touched[rel][1]
            if digest is None or _hash(_read(_path(run.root, rel))) != digest:
                continue
            qualifying = [check for check in checks if check["status"] == "verified_passed" and rel in check["artifacts"]]
            if not qualifying:
                continue
            title, summary = f"Verified: {rel}", qualifying[0]["summary"]
            with self._changed:
                if self._memory is not None:
                    entry = self._memory.promote_verified_fact(
                        run.workspace_id, run.root, kind="artifact", title=title, content=summary, source_path=rel,
                        verification_passed=True, executed_checks_count=len(qualifying),
                    ).to_dict()
                    if entry["source_sha256"] != digest:
                        self._memory.delete_entry(run.workspace_id, entry["memory_id"])
                        continue
                else:
                    entry = self._store_memory(run.workspace_id, "artifact", title, summary, "verified_fact", rel, digest)
                self._memory_event(run.workspace_id, {"operation": "upsert", "entry": entry}, run)

    def _provider_error(self, run: _Run, cfg: EndpointConfig, exc: Exception) -> ProviderError:
        provider = "Ollama" if cfg.provider_type == "ollama" else run.provider_settings["cloud_preset"]
        detail = self._safe(_provider_detail(exc), run.api_key)[:1200]
        return ProviderError(
            f"{provider}: {detail}", provider_type=cfg.provider_type,
            status_code=getattr(exc, "status_code", None), retryable=getattr(exc, "retryable", False),
            deadline_exceeded=getattr(exc, "deadline_exceeded", False),
        )

    def _client(self, run: _Run, cfg: EndpointConfig, role: str, factory: Callable | None) -> _StreamingClient:
        def provider_error(exc: Exception) -> ProviderError:
            return self._provider_error(run, cfg, exc)

        try:
            if factory is not None:
                raw = _invoke(factory, cfg, {}, zero_arg=True)
            elif cfg.provider_type == "ollama":
                raw = OllamaClient(cfg)
            else:
                raw = OpenAICompatClient(cfg, api_key=run.api_key)
        except (ProviderError, OSError, HTTPException) as exc:
            raise provider_error(exc) from None
        return _StreamingClient(raw, lambda text: self._delta(run, role if role == "orchestrator" else f"worker:{run.dispatch}", text),
                                lambda: self._boundary(run), run.cancel_event, provider_error)

    def _endpoints(self, run: _Run, local_only: bool) -> tuple[EndpointConfig, EndpointConfig]:
        settings = run.provider_settings
        cloud, local = settings["cloud_planner"], settings["ollama"]
        worker = ollama_worker(model=local["model"], base_url=local["base_url"], think=False)
        preset = self._presets[settings["cloud_preset"]]
        planner = worker if local_only else replace(preset, base_url=cloud["base_url"], model=cloud["model"], api_key_env=None)
        return planner, worker

    def _local_only(self, run: _Run, route: str) -> bool:
        mode = run.provider_settings["mode"]
        return mode == "local_only" or route in {"single_file", "swarm"} or (
            mode == "auto" and not run.api_key and self._orchestrator_factory is None
        )

    def _converse(self, run: _Run, route: str, local_only: bool) -> tuple[str, dict]:
        endpoint, _ = self._endpoints(run, local_only)
        factory = self._worker_factory if local_only else self._orchestrator_factory
        client = self._client(run, endpoint, "orchestrator", factory)
        system = ("You are Mini Hivo Studio. Answer the user directly without making workspace changes."
                  if route == "chat" else "Inspect the project using the available read-only tools. Do not propose or perform mutations.")
        user = self._safe(run.request.message, run.api_key) + run.model_context
        messages: list[dict] = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        binding = None
        tools = None
        if route == "inspect":
            hooks = HookRegistry()
            hooks.on_pre_tool(lambda name, args, ctx: self._before_tool(run, name, args, ctx))
            binding = create_tool_binding("research_worker", context=ToolContext(
                run.root, allowed_commands=(), hooks=hooks, scratch_dir=self.scratch_dir / run.run_id,
            ))
            tools = binding.render_tools()["tools"]
        deadline = time.monotonic() + 180
        for _ in range(6):
            response = client.chat(messages, tools=tools, deadline_monotonic=deadline)
            if response.effective_finish_reason in {"length", "incomplete", "content_filter", "token_limit"}:
                raise ProviderError("Provider reply ended before completion.")
            if not response.tool_calls or binding is None:
                if not response.content.strip():
                    raise ProviderError("Provider did not return an answer.")
                return response.content, response.usage.to_dict()
            raw_message = response.to_assistant_message(wire_format=endpoint.provider_type)
            messages.append(raw_message)
            receipts = binding.execute_response({"content": response.content, "tool_calls": list(response.tool_calls)})
            for i, (tool, result, observation) in enumerate(receipts):
                self._tool_end(run, "orchestrator", tool.name, bool(result.get("ok")), result.get("error_code"))
                messages.append({"role": "tool", "name": tool.name,
                                 "tool_call_id": raw_message["tool_calls"][i].get("id", tool.call_id), "content": observation})
            if len(json.dumps(messages)) > 60_000:
                raise ServiceError(409, "Inspection reached the short-term context budget.")
        raise ServiceError(409, "Inspection reached its turn limit.")

    def _engine(self, run: _Run, local_only: bool, *, retry_temp: float | None = None) -> tuple[str, str, dict | None]:
        planner, worker = self._endpoints(run, local_only)
        if retry_temp is not None:
            worker = replace(worker, temperature=retry_temp)
        planner_factory = self._worker_factory if local_only else self._orchestrator_factory
        orch_client = self._client(run, planner, "orchestrator", planner_factory)
        worker_client = self._client(run, worker, "worker", self._worker_factory)
        hooks = HookRegistry()
        hooks.on_pre_tool(lambda name, args, ctx: self._before_tool(run, name, args, ctx))
        runner = _DesktopRunner(
            self, run, HybridRunConfig(planner, worker, include_run_command=False, allowed_commands=(),
                                      max_elapsed_sec=900, max_history_chars=36_000, worker_max_history_chars=18_000),
            orchestrator_client=orch_client, worker_client=worker_client, hooks=hooks,
            event_callback=lambda event, data: self._runner_event(run, event, data),
            scratch_dir=self.scratch_dir / run.run_id, user_prompter=lambda q, opts: self._ask(run, q, opts),
        )
        request = self._safe(self._accepted_text(run), run.api_key)
        if not local_only or not run.targets:
            scope = f"\nCurrent authorized file targets: {_json(run.targets)}." if run.targets else ""
            result = runner.run(request + scope + run.model_context)
            status, response = result.status, result.final_response
            if status == "provider_error":
                response = result.error or ""
            elif status == "completed" and not result.modified_files:
                failed_worker = next((r for r in reversed(result.worker_runs) if r.status == "provider_error"), None)
                if failed_worker is not None:
                    status, response = "provider_error", failed_worker.error or ""
            return status, response, (result.orchestrator_usage + result.worker_usage).to_dict()
        binding = create_tool_binding("orchestrator", context=ToolContext(
            run.root, allowed_commands=(), hooks=hooks, scratch_dir=self.scratch_dir / run.run_id,
        ))
        deadline = time.monotonic() + 300
        usage = None
        written_prereqs: list[str] = []
        has_arabic = any("\u0600" <= ch <= "\u06ff" for ch in request)
        for index, rel in enumerate(run.targets, 1):
            self._boundary(run)
            existing_bytes = _read(_path(run.root, rel))
            is_code_ext = Path(rel).suffix.lower() in _WEB | {".py"}
            source_draft = (
                not run.delete_only
                and self._worker_factory is None
                and existing_bytes is None
                and retry_temp is None
                and is_code_ext
            )
            fenced_direct = (
                not run.delete_only
                and self._worker_factory is None
                and is_code_ext
                and (
                    (existing_bytes is not None and len(existing_bytes) <= 8000)
                    or (existing_bytes is None and retry_temp is not None)
                )
            )
            protocol = "grammar_json" if self._worker_factory is None else "native"
            profile = ToolProfile(tool_protocol=protocol, max_active_tools=3, model_id=worker.model)
            lang_hint = (
                " Keep all visible user-facing headings and text in Arabic as requested (do not translate to English)."
                if has_arabic else ""
            )
            detail = (
                f"\nProduce only {rel}. The whole project uses these paths: {_json(run.targets)}. "
                f"Keep references relative and use these names.{lang_hint}"
            )
            if len(run.targets) == 1 and Path(rel).suffix.lower() in {".html", ".htm"} and not _INTERACTIVE.search(request):
                detail += " Do not add scripts, stylesheets or external resources unless the user requested them."
            prereq_ctx = run.model_context
            if written_prereqs:
                excerpts: list[str] = []
                for prev in written_prereqs[:3]:
                    prev_bytes = _read(_path(run.root, prev))
                    if prev_bytes:
                        excerpts.append(f"--- Read-only verified prerequisite {prev} ---\n{prev_bytes.decode('utf-8', errors='replace')[:2400]}")
                if excerpts:
                    prereq_ctx = (prereq_ctx + "\n\n" + "\n\n".join(excerpts))[:6000]
            if fenced_direct:
                current_block = ""
                if existing_bytes is not None:
                    original_text = existing_bytes.decode("utf-8-sig", errors="replace")
                    current_block = (
                        f"\n\nCurrent file `{rel}` (preserve all existing required behavior/elements unless asked to change):\n"
                        f"```\n{original_text}\n```"
                    )
                bf_messages = [
                    {
                        "role": "system",
                        "content": (
                            "Return ONLY one complete markdown fenced code block containing the full updated file "
                            "source. Do not return unified diffs, explanations, or prose outside the single code fence."
                        ),
                    },
                    {
                        "role": "user",
                        "content": f"Task:\n{request}{detail}\n\n{prereq_ctx}{current_block}".strip(),
                    },
                ]
                bf_resp = worker_client.chat(
                    bf_messages,
                    tools=None,
                    response_format=None,
                    temperature=retry_temp if retry_temp is not None else 0.0,
                    deadline_monotonic=deadline,
                )
                usage = bf_resp.usage if usage is None else usage + bf_resp.usage
                fence_match = re.search(r"```(?:[A-Za-z0-9_+-]+)?\r?\n(.*?)```", bf_resp.content, flags=re.S)
                draft_src = fence_match.group(1) if fence_match else ""
                if draft_src.strip():
                    self._guard_dispatch(run, {"task": request, "target_files": [rel], "allow_delete": False})
                    wrapped_orch = _WorkerBindingAdapter(binding, lambda *args: self._apply_mutation(run, *args))
                    w_bind = wrapped_orch.spawn_worker_binding({"task": request, "target_files": [rel]}, worker_profile=profile)
                    env_res, _ = w_bind.execute_call(
                        "write_file",
                        {"path": rel, "content": draft_src, "overwrite": True},
                    )
                    if env_res.get("ok") and env_res.get("data", {}).get("syntax_ok", True):
                        written_prereqs.append(rel)
                        continue
            report = runner._run_worker(dispatch_index=index, orch_binding=binding,
                                        packet={"task": request + detail, "target_files": [rel], "context": prereq_ctx,
                                                "allow_delete": run.delete_only},
                                        worker_profile=profile, deadline=deadline, trace=[], source_draft=source_draft)
            usage = report.usage if usage is None else usage + report.usage
            if report.status != "done" and source_draft and self._worker_factory is None:
                fallback_msgs = [
                    {
                        "role": "system",
                        "content": (
                            "Return ONLY one complete markdown fenced code block containing the full file source. "
                            "No prose before or after the fence."
                        ),
                    },
                    {"role": "user", "content": f"{request}{detail}\n\n{prereq_ctx}".strip()},
                ]
                fb_resp = worker_client.chat(
                    fallback_msgs, tools=None, response_format=None, temperature=0.3, deadline_monotonic=deadline,
                )
                usage = fb_resp.usage if usage is None else usage + fb_resp.usage
                m_fence = re.search(r"```(?:[A-Za-z0-9_+-]+)?\r?\n(.*?)```", fb_resp.content, flags=re.S)
                fb_src = m_fence.group(1) if m_fence else ""
                if fb_src.strip():
                    self._guard_dispatch(run, {"task": request, "target_files": [rel], "allow_delete": False})
                    wrapped_orch = _WorkerBindingAdapter(binding, lambda *args: self._apply_mutation(run, *args))
                    w_bind = wrapped_orch.spawn_worker_binding({"task": request, "target_files": [rel]}, worker_profile=profile)
                    fb_env, _ = w_bind.execute_call(
                        "write_file", {"path": rel, "content": fb_src, "overwrite": True},
                    )
                    if fb_env.get("ok") and fb_env.get("data", {}).get("syntax_ok", True):
                        written_prereqs.append(rel)
                        continue
            if report.status != "done":
                return report.status, (report.error or "") if report.status == "provider_error" else "", usage.to_dict()
            written_prereqs.append(rel)
        return "completed", "", usage.to_dict() if usage is not None else None

    def _swarm_event(self, run: _Run, event: str, data: dict[str, Any]) -> None:
        if event not in {"stage_started", "stage_completed", "layer_catch"}:
            return
        status = data.get("status", "completed" if event == "stage_completed" else "active")
        if status == "failed" and run.stop == "cancelled":
            status = "cancelled"
        summary = data.get("summary")
        self._agent(
            run, data["node_id"], status, self._safe(data["label"], run.api_key),
            role=data["role"], parent_id=data["parent_id"], depth=data["depth"], kind=data["role"],
            target_files=data.get("target_files"), current_action=data.get("current_action"),
            summary=self._safe(summary, run.api_key) if isinstance(summary, str) else None,
        )

    def _swarm(self, run: _Run) -> tuple[VerificationCheckRecord, dict]:
        _, worker = self._endpoints(run, local_only=True)
        request = self._safe(self._accepted_text(run), run.api_key)
        swarm_stage = self.scratch_dir / _id("swarm")
        swarm_stage.mkdir(parents=True, mode=0o700)
        try:
            self._boundary(run)
            run.dispatch += 1
            agent = f"worker:{run.dispatch}"
            self._agent(run, agent, "active", "Local swarm", parent_id="orchestrator", depth=1,
                        kind="worker", target_files=run.targets)
            worker_client = self._client(run, worker, "worker", self._worker_factory)
            result = run_local_swarm(
                swarm_stage, request + run.model_context, model=worker.model, base_url=worker.base_url,
                client=worker_client, target_files=run.targets or None, enable_falsifier=True,
                enable_integration_layer=True,
                enable_browser_layer=not run.targets or any(p.lower().endswith((".html", ".htm")) for p in run.targets),
                sandbox_executor=self._sandbox_executor,
                event_callback=lambda event, data: self._swarm_event(run, event, data),
            )
            self._boundary(run)
            usage = TokenUsage(result.total_prompt_tokens, result.total_completion_tokens,
                               result.total_prompt_tokens + result.total_completion_tokens).to_dict()
            check = VerificationCheckRecord(
                check_id="local_swarm_5layer", kind="swarm_verification", name="5-Layer Autonomous Swarm Verifier",
                status="verified_failed", summary="The local swarm did not return any verified artifacts.",
                details={"role_calls": dict(result.role_calls), "layer_catches": dict(result.layer_catches),
                         "elapsed_ms": result.elapsed_ms}, artifacts=(),
            )
            # The v2 engine returns status="verified" with stop_reason="completed".
            if result.status not in {"verified", "completed"}:
                return replace(check, summary=result.error or result.stop_reason), usage
            if not result.artifact_sha256:
                return check, usage

            try:
                targets = self._clean_paths(run.root, list(result.artifact_sha256))
                scope = {os.path.normcase(p) for p in targets}
                if len(targets) != len(result.artifact_sha256) or (run.targets and scope != run.scope):
                    return replace(check, summary="Swarm artifacts do not match the authorized file scope."), usage
                sources = {}
                for rel, digest in zip(targets, result.artifact_sha256.values()):
                    blob = _read(_path(swarm_stage, rel))
                    if not blob or _hash(blob) != digest:
                        return replace(check, summary=f"Staged swarm artifact failed its integrity check: {rel}."), usage
                    sources[rel] = blob.decode("utf-8")
            except (ServiceError, OSError, UnicodeError):
                return replace(check, summary="The staged swarm artifacts could not be read safely."), usage

            packet = {"task": request, "target_files": targets}
            self._guard_dispatch(run, packet)
            run.targets, run.scope = targets, scope
            tasks = tuple(PlanTaskItem(f"file-{i}", f"Implement {rel}", "", (rel,), (), (), "pending", "not_run", None)
                          for i, rel in enumerate(targets, 1))
            self._publish_plan(run, self._plan(run, tasks, approved=run.state["plan"]["approved"]))
            hooks = HookRegistry()
            hooks.on_pre_tool(lambda name, args, ctx: self._before_tool(run, name, args, ctx))
            base = create_tool_binding("orchestrator", context=ToolContext(
                run.root, allowed_commands=(), hooks=hooks, scratch_dir=self.scratch_dir / run.run_id,
            ))
            binding = _WorkerBindingAdapter(base, lambda *args: self._apply_mutation(run, *args)).spawn_worker_binding(packet)
            for rel, content in sources.items():
                receipt, _ = binding.execute_call("write_file", {"path": rel, "content": content, "overwrite": True})
                self._tool_end(run, agent, "write_file", bool(receipt.get("ok")), receipt.get("error_code"))
                if not receipt.get("ok"):
                    return replace(check, summary=f"The desktop runtime could not apply swarm artifact {rel}."), usage
            return replace(check, status="verified_passed", summary="The staged files passed local swarm verification.",
                           artifacts=targets), usage
        finally:
            shutil.rmtree(swarm_stage, ignore_errors=True)

    def _build(self, run: _Run, route: str, local_only: bool) -> tuple[str, str, str, list[str], dict | None]:
        self._rationale(run, "Identify exact file targets and verify observable behavior independently of model output.")
        if _PATH_ESCAPE.search(run.request.message):
            raise ServiceError(403, "The request contains a path outside the project's relative file scope.")
        planned = run.intake.plan.tasks if run.intake and run.intake.plan else ()
        paths = tuple(dict.fromkeys(p for task in planned for p in task.target_files)) or _targets(run.request.message)
        run.targets = self._clean_paths(run.root, paths)
        run.delete_only = bool(_DELETE_REQUEST.search(run.request.message) and run.targets and all(
            re.search(r"(?<![\w/])" + re.escape(path) + r"(?![\w/])", run.request.message, re.I) for path in run.targets
        ) and not re.search(r"\b(?:from|in|inside|within)\b", run.request.message, re.I))
        if route == "swarm" and run.delete_only:
            raise ServiceError(400, "Swarm mode generates files; it cannot delete existing files.")
        if route != "swarm" and not run.targets and (local_only or route == "single_file"):
            answer = self._ask(run, "Which workspace-relative files should this task create or change?")
            run.targets = self._clean_paths(run.root, list(_targets(answer)) or [item.strip() for item in answer.splitlines() if item.strip()])
        if route == "single_file" and len(run.targets) != 1:
            raise ServiceError(400, "Single-file mode requires one exact target file.")
        run.scope = {os.path.normcase(p) for p in run.targets}
        descriptions = ([(f"file-{i}", f"Implement {rel}", (rel,)) for i, rel in enumerate(run.targets, 1)]
                        or [("intake", "Identify and approve exact target files", ())])
        tasks = planned or tuple(PlanTaskItem(key, title, "", paths, (), (), "pending", "not_run", None) for key, title, paths in descriptions)
        self._publish_plan(run, self._plan(run, tasks))
        if route != "swarm" and run.targets and (run.delete_only or all(_read(_path(run.root, rel)) is not None for rel in run.targets)):
            before, checks = self._verify(run, run.targets)
            if before == "verified_passed":
                self._verification(run, "already_verified", checks)
                self._final_plan(run, "already_verified")
                return "already_verified", "The requested behavior was already present. No files were changed.", "already_verified", [], None
        if run.request.approval_policy == "plan_approval" or route == "plan_first":
            self._approval(run, "plan", run.targets, "Review the plan before any workspace changes.")
        swarm_check = None
        if route == "swarm":
            check, usage = self._swarm(run)
            swarm_check = self._public_check(check, run)
            if check.status == "verified_failed":
                files, _ = self._settle_diffs(run)
                self._verification(run, "verified_failed", [swarm_check])
                self._final_plan(run, "verified_failed")
                return "failed", swarm_check["summary"], "verified_failed", files, usage
            engine_status, response = "completed", ""
        else:
            if not local_only and not run.api_key and self._orchestrator_factory is None:
                raise ProviderError("Cloud planner key is missing. Configure a key or select local-only Ollama.")
            engine_status, response, usage = self._engine(run, local_only)
        self._boundary(run)
        files, conflict = self._settle_diffs(run)
        self._verification(run, "running", [])
        self._rationale(run, "Check the actual workspace artifacts against the requested behavior.")
        verdict, checks = self._verify(run, run.targets)
        if swarm_check is not None:
            checks = [
                chk for chk in checks
                if not (chk.get("status") == "verification_unavailable" and chk.get("summary") == "No independent Python behavior was specified.")
            ]
            checks.append(swarm_check)
            statuses = [chk["status"] for chk in checks]
            if "verified_failed" in statuses:
                verdict = "verified_failed"
            elif "verification_unavailable" in statuses:
                verdict = "verification_unavailable"
            elif "verified_passed" in statuses:
                verdict = "verified_passed"
        if (
            route != "swarm"
            and local_only
            and self._worker_factory is None
            and not conflict
            and engine_status == "completed"
            and verdict == "verified_failed"
            and not run.delete_only
            and run.targets
        ):
            for _retry_idx in range(2):
                if verdict == "verified_passed" or conflict:
                    break
                hint_parts: list[str] = []
                for chk in checks:
                    if chk.get("status") != "verified_failed":
                        continue
                    part = str(chk.get("summary") or "")[:120]
                    details = chk.get("details")
                    if isinstance(details, dict):
                        for case_row in (details.get("cases") or [])[:2]:
                            if isinstance(case_row, dict) and case_row.get("problems"):
                                probs = ", ".join(str(p) for p in case_row["problems"][:2])
                                err_line = str(case_row.get("stderr") or "").strip().splitlines()
                                err_snip = f" ({err_line[0][:90]})" if err_line else ""
                                part = f"{part}: {probs}{err_snip}"
                    if part:
                        hint_parts.append(part)
                pub_hint = "; ".join(hint_parts)[:320]
                if not pub_hint:
                    break
                self._rationale(run, f"Applying bounded local repair ({_retry_idx + 1}/2): {pub_hint}")
                prev_ctx = run.model_context
                saved_candidate: dict[str, bytes | None] = {}
                rejected_excerpts: list[str] = []
                for rel in run.targets:
                    cur_b = _read(_path(run.root, rel))
                    saved_candidate[rel] = cur_b
                    if cur_b:
                        rejected_excerpts.append(
                            f"Previous rejected draft `{rel}` (fix the bug below and return ONLY one complete code fence):\n"
                            f"```\n{cur_b.decode('utf-8', errors='replace')[:2000]}\n```"
                        )
                    if rel in run.touched:
                        pre_b = run.touched[rel][0]
                        target_p = _path(run.root, rel)
                        if pre_b is None:
                            target_p.unlink(missing_ok=True)
                        else:
                            atomic_write_bytes(target_p, pre_b)
                        run.touched[rel] = pre_b, _hash(pre_b)
                try:
                    rej_block = ("\n\n" + "\n".join(rejected_excerpts)) if rejected_excerpts else ""
                    run.model_context = (
                        f"{prev_ctx}\n\n[VERIFICATION FAILURE TO FIX — DO NOT REPEAT THE REJECTED LOGIC]: {pub_hint}"
                        f"{rej_block}"
                    )[:6000]
                    retry_status, retry_resp, retry_usage = self._engine(run, local_only, retry_temp=0.35 * (_retry_idx + 1))
                    if retry_status == "completed" and all(_read(_path(run.root, rel)) is not None for rel in run.targets):
                        engine_status, response = retry_status, retry_resp or response
                        files, conflict = self._settle_diffs(run)
                        verdict, checks = self._verify(run, run.targets)
                    else:
                        for rel, cand_b in saved_candidate.items():
                            if cand_b is not None:
                                atomic_write_bytes(_path(run.root, rel), cand_b)
                        files, conflict = self._settle_diffs(run)
                        break
                finally:
                    run.model_context = prev_ctx
        if conflict or (verdict == "verified_passed" and not files):
            verdict = "verified_failed"
            summary = "A target was modified outside this runtime." if conflict else "No verified changes were attributable to this run."
            checks.append(_check("artifact_integrity", verdict, summary, run.targets).to_dict())
        if verdict == "verified_passed" and engine_status == "completed":
            files, conflict = self._settle_diffs(run, verify=True)
            if conflict:
                verdict = "verified_failed"
                checks.append(_check("artifact_integrity", verdict, "A target changed while verification was being finalized.", run.targets).to_dict())
        self._verification(run, verdict, checks)
        outcome = "verified" if verdict == "verified_passed" and engine_status == "completed" else (
            "failed_provider" if engine_status == "provider_error" else "failed"
        )
        self._final_plan(run, verdict if outcome == "verified" else (verdict if verdict != "verified_passed" else "not_run"))
        if outcome == "verified":
            self._promote(run, checks, files)
            return outcome, response or "The requested files passed independent verification.", verdict, files, usage
        relevant = ((response or "The model provider stopped before completing the request.") if outcome == "failed_provider" else
                    next((c["summary"] for c in checks if c["status"] == verdict), "The execution engine did not finish safely."))
        return outcome, relevant, verdict, files, usage

    def _final_plan(self, run: _Run, verdict: str) -> None:
        current = run.state["plan"]
        if not current:
            return
        done = verdict in {"verified_passed", "already_verified"}
        tasks = [{**task, "status": "done" if done else "blocked", "verification_status": verdict} for task in current["tasks"]]
        self._publish_plan(run, {**current, "tasks": tasks, "revision": current["revision"] + 1})

    def _execute(self, run: _Run) -> None:
        status, content, verdict, files, usage = "failed", "The desktop run did not complete.", "not_run", [], None
        try:
            self._boundary(run)
            self._agent(run, "orchestrator", "active", "Planner")
            route = _routing(run.request)
            intake = IntakeRouter(workspace_id=run.workspace_id, session_id=run.session_id, run_id=run.run_id)
            run.intake = intake.classify_and_compile_request(
                run.request.message, run.root, run.request.mode, run.request.approval_policy,
            )
            install = None
            if run.request.mode not in {"chat", "inspect"} and run.request.approval_policy in {"auto_safe", "plan_approval"}:
                install = _install_request(run.request.message)
            if run.intake.blocked_reason not in (None, "CONTEXT_INSUFFICIENT") and (
                install is not None or route not in {"chat", "inspect"}
            ):
                raise ServiceError(403, "The request cannot be applied within the desktop file scope.", run.intake.blocked_reason)
            if install is not None:
                if install:
                    action = intake.check_action_approval("install", run.root, command=install)
                    if action.blocked_reason is not None:
                        raise ServiceError(403, "The installation command is outside the desktop scope.", action.blocked_reason)
                tasks = run.intake.plan.tasks if run.intake.plan else ()
                files = self._clean_paths(run.root, [path for task in tasks for path in task.target_files])
                self._approval(run, "install", files, "Confirm package installation.",
                               command=self._safe(install, run.api_key) if install else None)
                raise ServiceError(403, "Package installation is not available in the desktop execution sandbox.")
            if run.request.mode == "auto" and run.intake.plan is not None:
                route = "hybrid"
            elif run.request.mode == "auto" and run.intake.effective_mode in {"chat", "inspect"}:
                route = run.intake.effective_mode
            local_only = self._local_only(run, route)
            run.model_context = self._context(run)
            if route in {"chat", "inspect"}:
                if not local_only and not run.api_key and not self._orchestrator_factory:
                    raise ProviderError("Cloud planner key is missing. Configure a key or select local-only Ollama.")
                self._rationale(run, "Use read-only chat or workspace inspection; no workspace writes are authorized.")
                content, usage = self._converse(run, route, local_only)
                status = "completed"
            else:
                status, content, verdict, files, usage = self._build(run, route, local_only)
            self._boundary(run)
        except KeyboardInterrupt:
            status = "cancelled" if run.stop == "cancelled" or not run.stop else "failed"
            content = {"approval_rejected": "The requested action was not approved.",
                       "interaction_timeout": "The run timed out waiting for a user decision."}.get(run.stop, "Run cancelled at a safe boundary.")
            files, _ = self._settle_diffs(run)
            if run.state["run"]["verification_status"] == "running":
                verdict = "verification_unavailable"
        except ProviderError as exc:
            status, content = "failed_provider", self._safe(str(exc), run.api_key)
            files, _ = self._settle_diffs(run)
        except (ServiceError, OSError, ValueError) as exc:
            status, content = "failed", self._safe(str(exc), run.api_key) if isinstance(exc, ServiceError) else "The runtime encountered an invalid or inaccessible workspace artifact."
            files, _ = self._settle_diffs(run)
        except Exception as exc:
            status, content = "failed", f"The runtime stopped before completion ({type(exc).__name__})."
            files, _ = self._settle_diffs(run)
        finally:
            shutil.rmtree(self.scratch_dir / run.run_id, ignore_errors=True)
            with self._changed:
                try:
                    self._finish(run, status, content, verdict, files, usage)
                finally:
                    self._active.pop(run.session_id, None)
                    self._release_writer(run.workspace_id)

    def _finish(self, run: _Run, status: str, content: str, verdict: str, files: list[str], usage: dict | None) -> None:
        with self._changed, self._db:
            if run.stop == "cancelled" and status != "cancelled":
                status, content = "cancelled", "Run cancelled at a safe boundary."
            if verdict == "not_run" and run.state["run"]["verification_status"] == "running":
                verdict = "verification_unavailable"
            agent_status = "completed" if status in {"completed", "verified", "already_verified"} else ("cancelled" if status == "cancelled" else "failed")
            now = utc_now()
            for key, event in (("approvals", "approval.resolved"), ("clarifications", "clarification.resolved")):
                for record in run.state[key].values():
                    if record["status"] == "pending":
                        record["status"] = "cancelled" if status == "cancelled" else "expired"
                        self._run_event(run, event, record)
            for (agent, tool), started in run.tools.items():
                for tool_id in started:
                    self._run_event(run, "tool.completed", {"tool_call_id": tool_id, "tool": tool, "name": tool,
                                                             "agent_id": agent, "ok": False, "error_code": "RUN_STOPPED"})
            for agent in list(run.state["active_agents"].values()):
                if agent["status"] in {"active", "waiting"}:
                    self._agent_locked(run, agent["agent_id"], agent_status, agent["label"])
            self._store_message(run, self._message(run, "assistant", content, usage=usage), "message.completed")
            self._status_locked(run, status, verification_status=verdict, finished_at=now,
                                modified_files=files, file_changes=len(files), error=content if status.startswith("failed") else None)


class _WorkerBindingAdapter:
    def __init__(self, base: Any, mutate: Callable) -> None:
        self.base, self.mutate = base, mutate

    def spawn_worker_binding(self, *args: Any, **kwargs: Any) -> Any:
        binding = self.base.spawn_worker_binding(*args, **kwargs)

        def wrap(spec: Any) -> Any:
            def apply(arguments: dict, context: ToolContext) -> dict:
                return self.mutate(spec.name, spec.handler, arguments, context)
            return replace(spec, handler=apply)

        return replace(binding, specs=tuple(wrap(spec) if spec.effect == "write" else spec for spec in binding.specs))


class _DesktopRunner(HybridAgentRunner):
    """Decorate v2's fenced worker binding, including delete tools and worker rollback."""

    def __init__(self, service: MiniHivoDesktopService, run: _Run, config: HybridRunConfig, **kwargs: Any) -> None:
        super().__init__(run.root, config, **kwargs)
        self.desktop, self.studio_run = service, run

    def _run_worker(self, *, orch_binding: Any, packet: Mapping, **kwargs: Any) -> Any:
        service, run = self.desktop, self.studio_run
        service._guard_dispatch(run, packet)
        with service._changed:
            since = service._db.execute("SELECT COALESCE(MAX(ordinal), 0) FROM studio_mutations").fetchone()[0]
        wrapped = _WorkerBindingAdapter(orch_binding, lambda *args: service._apply_mutation(run, *args))
        report = super()._run_worker(orch_binding=wrapped, packet=packet, **kwargs)
        if report.rolled_back:
            service._rewind_worker(run, since)
        return report
