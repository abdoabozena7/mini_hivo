"""Read-only Git and allowlisted terminal inspection for registered workspaces."""

from __future__ import annotations

import ast
from collections.abc import Callable, Mapping
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time

from hivo.tools.process_tool import _launch_owned

from .runtime_common import ServiceError, _id
from .workspace_files import _MAX_FILE, _path, _read, _walk


_InspectionExecutable = Callable[[str, Path, dict[str, str]], str]
_InspectionCapture = Callable[[list[str], Path, dict[str, str], float, int], subprocess.CompletedProcess[bytes]]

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
    """Run Git inspection without trusting executables or filters from the workspace."""

    def __init__(
        self, root: Path, deadline: float, *, executable_fn: _InspectionExecutable, capture_fn: _InspectionCapture,
    ) -> None:
        self.root, self.deadline = root, deadline
        self.env = _inspection_env(root)
        self.executable = executable_fn("git", root, self.env)
        self._capture = capture_fn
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
        return self._capture(argv, self.root, self.env, self.deadline, limit)


def _workspace_git(
    root: Path, deadline: float, *, executable_fn: _InspectionExecutable, capture_fn: _InspectionCapture,
) -> _WorkspaceGit | None:
    try:
        git = _WorkspaceGit(root, deadline, executable_fn=executable_fn, capture_fn=capture_fn)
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


def _inspection_output(
    raw: bytes, limit: int, *, redact: Callable[[str], str], patch_root: Path | None = None, graph: bool = False,
) -> tuple[str, bool]:
    public = raw if patch_root is None else _public_git_patch(patch_root, raw, graph=graph)
    redacted = redact(public.decode("utf-8", errors="replace")).encode("utf-8")
    return redacted[:limit].decode("utf-8", errors="ignore"), max(len(raw), len(redacted)) > limit


def inspect_git_status(
    root: Path, *, executable_fn: _InspectionExecutable, capture_fn: _InspectionCapture, redact: Callable[[str], str],
) -> dict:
    """Report Git branch and changes for accessible workspace paths."""
    try:
        git = _workspace_git(root, time.monotonic() + 8, executable_fn=executable_fn, capture_fn=capture_fn)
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
        changed.append(redact(name))
        lines.append(f"{code} {rendered}")
    summary = "\n".join(lines) or "Working tree clean."
    if len(raw.stdout) > _GIT_OUTPUT_LIMIT:
        summary += "\n[Git status truncated.]"
    branch_name = _inspection_output(branch.stdout.strip(), 4096, redact=redact)[0] if branch.returncode == 0 else ""
    status_text, _ = _inspection_output(summary.encode("utf-8"), _GIT_OUTPUT_LIMIT, redact=redact)
    return {"is_repo": True, "branch": branch_name or None, "status_text": status_text, "changed_files": changed}


def inspect_git_diff(
    root: Path, *, executable_fn: _InspectionExecutable, capture_fn: _InspectionCapture, redact: Callable[[str], str],
) -> dict:
    """Return a bounded worktree diff that excludes protected paths."""
    try:
        git = _workspace_git(root, time.monotonic() + 8, executable_fn=executable_fn, capture_fn=capture_fn)
        if git is None:
            return {"is_repo": False, "diff": "", "truncated": False}
        result = git.run("diff", "--", ".")
        if result.returncode:
            raise OSError("Git diff did not complete.")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        raise ServiceError(503, "Git diff could not be collected within the inspection limits.") from None
    text, truncated = _inspection_output(result.stdout, _GIT_OUTPUT_LIMIT, redact=redact, patch_root=root)
    return {"is_repo": True, "diff": text, "truncated": truncated}


def _run_isolated_tests(
    root: Path, args: list[str], deadline: float, *, scratch_dir: Path,
    executable_fn: _InspectionExecutable, capture_fn: _InspectionCapture,
) -> subprocess.CompletedProcess[bytes]:
    from .docker_sandbox import DEFAULT_IMAGE

    env = _inspection_env(root)
    docker = executable_fn("docker", root, env)
    if scratch_dir.resolve() != scratch_dir or any(ch in str(scratch_dir) for ch in ',"\r\n'):
        raise OSError("The test staging directory is unavailable.")
    stage = scratch_dir / _id("terminal")
    stage.mkdir(parents=True, mode=0o700)
    container = _id("studio-tests")
    try:
        total = 0
        for count, (rel, source, is_dir) in enumerate(_walk(root), 1):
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
        return capture_fn(argv, root, env, deadline, _COMMAND_OUTPUT_LIMIT)
    except subprocess.TimeoutExpired:
        try:
            capture_fn([docker, "rm", "--force", container], root, env, time.monotonic() + 1, 4096)
        except (OSError, subprocess.SubprocessError):
            pass
        raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def execute_workspace_command(
    root: Path, data: Mapping, *, scratch_dir: Path, allow_test_runs: bool,
    executable_fn: _InspectionExecutable, capture_fn: _InspectionCapture, redact: Callable[[str], str],
) -> dict:
    """Run an allowlisted inspection command or an explicitly enabled isolated test."""
    raw = data.get("command")
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 500:
        raise ServiceError(400, "Command must be a non-empty string of at most 500 characters.")
    command = raw.strip()
    result = {"command": redact(command), "cwd": redact(str(root)), "risk": "safe", "status": "failed",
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
        elif args[:3] == ["python", "-m", "unittest"] and allow_test_runs:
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
            git = _WorkspaceGit(root, deadline, executable_fn=executable_fn, capture_fn=capture_fn)
            if not git.prepare():
                return {**result, "message": "Not a git repository."}
            process = git.run(*argv, limit=_COMMAND_OUTPUT_LIMIT)
        elif kind == "unittest":
            process = _run_isolated_tests(
                root, argv, deadline, scratch_dir=scratch_dir, executable_fn=executable_fn, capture_fn=capture_fn,
            )
        else:
            process = capture_fn(argv, root, _inspection_env(root), deadline, _COMMAND_OUTPUT_LIMIT)
    except subprocess.TimeoutExpired as exc:
        stdout, _ = _inspection_output(
            exc.stdout or b"", _COMMAND_OUTPUT_LIMIT, redact=redact, patch_root=patch_root, graph=graph,
        )
        stderr, _ = _inspection_output(exc.stderr or b"", _COMMAND_OUTPUT_LIMIT, redact=redact)
        return {**result, "stdout": stdout, "stderr": stderr,
                "message": "Command exceeded the 15-second inspection deadline."}
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        if kind == "unittest":
            return {**result, "status": "blocked", "message": "The workspace could not be staged for isolated test execution."}
        return {**result, "message": "The inspection command could not be run."}
    stdout, stdout_truncated = _inspection_output(
        process.stdout, _COMMAND_OUTPUT_LIMIT, redact=redact, patch_root=patch_root, graph=graph,
    )
    stderr, stderr_truncated = _inspection_output(process.stderr, _COMMAND_OUTPUT_LIMIT, redact=redact)
    if kind == "unittest" and process.returncode == 125:
        return {**result, "status": "blocked", "message": "Isolated test execution requires a locally available Docker image."}
    status = "completed" if process.returncode == 0 else "failed"
    message = "Read-only check completed." if status == "completed" else f"Check exited with code {process.returncode}."
    if stdout_truncated or stderr_truncated:
        message += " Output was truncated."
    return {**result, "status": status, "exit_code": process.returncode, "stdout": stdout, "stderr": stderr, "message": message}
