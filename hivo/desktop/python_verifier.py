"""Prompt-derived behavioral verifier for Python projects.

The candidate project is always copied into a disposable staging directory and
executed there, so the user's real workspace never receives ``__pycache__``,
``.pyc`` files, fixtures or any other artifact. Execution goes through either an
injected container executor (``DockerSandbox`` duck-type) or an isolated local
interpreter (``-I -B``, scrubbed environment, closed stdin, strict timeout).

Checks (each one a ``VerificationCheckRecord``):

* ``python_syntax_gate``   - ``ast.parse`` plus an import smoke test of modified ``.py`` files.
* ``python_existing_tests`` - the project's own ``unittest`` / ``pytest`` suite (regression guard).
* ``python_cli_valid``     - CLI entrypoint on valid input: exit 0, stdout substrings / JSON.
* ``python_cli_corrupt``   - CLI entrypoint on malformed input: non-zero exit, no raw traceback.
* ``python_json_brownfield`` - ``--json`` works AND the legacy human-readable mode is preserved.

Completion prose is never consulted: only observed process behavior counts, so a
broken script is always ``verified_failed``.

Executor duck-type: ``executor.run(command, *, cwd, timeout, env, stdin)`` returns an
object (or mapping) exposing ``exit_code`` (or ``returncode``), ``stdout``, ``stderr``
and optionally ``timed_out``. ``command`` is a full argv whose first item is
``container_python``; ``cwd`` is the staged project directory the executor must run in.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Protocol

from .protocol import (
    VERIFICATION_STATUSES,
    JsonObject,
    VerificationCheckRecord,
    VerificationStatus,
    redact_sensitive_text,
)

CHECK_KIND = "python_behavior"
TRACEBACK_MARKER = "Traceback (most recent call last):"

_SKIP_DIRS = frozenset({
    ".git", "__pycache__", ".venv", "venv", "env", "node_modules", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".tox", ".idea", ".vscode", "site-packages",
})
_MAX_STAGE_FILES = 20000
_MAX_OUTPUT_CHARS = 200_000
_DETAIL_CHARS = 1500
_IMPORT_GATE_SKIP = frozenset({"setup.py", "conftest.py"})


def _remove_scratch(path: Path) -> None:
    """Delete the scratch tree without letting a read-only file or transient lock mask the records."""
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

_RUN_ENTRY = (
    "import os, runpy, sys\n"
    "sys.path.insert(0, os.getcwd())\n"
    "entry = sys.argv[1]\n"
    "sys.argv = [entry] + sys.argv[2:]\n"
    "runpy.run_path(entry, run_name='__main__')\n"
)
_IMPORT_GATE = (
    "import importlib.util, os, sys, traceback\n"
    "sys.path.insert(0, os.getcwd())\n"
    "rel = sys.argv[1]\n"
    "try:\n"
    "    spec = importlib.util.spec_from_file_location('__hivo_import_gate__', rel)\n"
    "    mod = importlib.util.module_from_spec(spec)\n"
    "    sys.modules[spec.name] = mod\n"
    "    spec.loader.exec_module(mod)\n"
    "except SystemExit:\n"
    "    pass\n"
    "except BaseException:\n"
    "    traceback.print_exc()\n"
    "    raise SystemExit(3)\n"
)
_UNITTEST_RUN = (
    "import os, sys, unittest\n"
    "root = os.getcwd()\n"
    "sys.path.insert(0, root)\n"
    "loader = unittest.TestLoader()\n"
    "suite = unittest.TestSuite()\n"
    "for rel in sys.argv[1:]:\n"
    "    directory = os.path.join(root, rel)\n"
    "    top = root if os.path.exists(os.path.join(directory, '__init__.py')) else directory\n"
    "    for pattern in ('test*.py', '*_test.py'):\n"
    "        suite.addTests(loader.discover(directory, pattern=pattern, top_level_dir=top))\n"
    "result = unittest.TextTestRunner(stream=sys.stderr, verbosity=1).run(suite)\n"
    "raise SystemExit(5 if result.testsRun == 0 else (0 if result.wasSuccessful() else 1))\n"
)
_PYTEST_RUN = (
    "import os, sys\n"
    "sys.path.insert(0, os.getcwd())\n"
    "import pytest\n"
    "raise SystemExit(pytest.main(['-q', '-p', 'no:cacheprovider'] + sys.argv[1:]))\n"
)


class SandboxExecutor(Protocol):
    """Container executor contract (``DockerSandbox`` duck-type)."""

    def run(
        self, command: Sequence[str], *, cwd: str, timeout: float,
        env: Mapping[str, str], stdin: str | None,
    ) -> Any: ...


@dataclass(frozen=True)
class CliCase:
    """One CLI invocation and the observable postconditions it must satisfy."""

    label: str = ""
    args: tuple[str, ...] = ()
    stdin: str | None = None
    files: Mapping[str, str] = field(default_factory=dict)
    stdout_contains: tuple[str, ...] = ()
    stdout_exact: str | None = None
    stderr_contains: tuple[str, ...] = ()
    expected_json: Any = None
    expected_json_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class PythonBehaviorSpec:
    target_files: tuple[str, ...] = ()
    entrypoint: str | None = None
    valid_cases: tuple[CliCase, ...] = ()
    corrupt_cases: tuple[CliCase, ...] = ()
    corrupt_required: bool = False
    require_clean_errors: bool = True
    require_error_message: bool = True
    allow_empty_stdout: bool = False
    run_existing_tests: bool = True
    json_requested: bool = False
    json_flag: str = "--json"
    json_cases: tuple[CliCase, ...] = ()
    legacy_cases: tuple[CliCase, ...] = ()
    legacy_not_json: bool = True
    case_timeout: float = 10.0
    test_timeout: float = 60.0


@dataclass(frozen=True)
class RunOutcome:
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    error: str | None = None


# --------------------------------------------------------------------------- helpers

def _rel_path(value: str) -> str:
    """Normalize a workspace-relative path, rejecting anything that could escape it."""
    text = str(value).replace("\\", "/")
    posix, windows = PurePosixPath(text), PureWindowsPath(text)
    if (not text or posix.is_absolute() or windows.is_absolute() or windows.drive
            or ".." in posix.parts):
        raise ValueError(f"unsafe relative path: {value!r}")
    return posix.as_posix()


def _iter_files(root: Path):
    for current, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.endswith(".egg-info"))
        for name in sorted(names):
            path = Path(current) / name
            if not path.is_symlink():
                yield path


def _stage_copy(source: Path, destination: Path) -> int:
    """Copy regular files only (no VCS/caches/venvs/symlinks); never touches ``source``."""
    count = 0
    destination.mkdir(parents=True, exist_ok=True)
    for path in _iter_files(source):
        if path.suffix in (".pyc", ".pyo"):
            continue
        count += 1
        if count > _MAX_STAGE_FILES:
            raise ValueError(f"workspace has more than {_MAX_STAGE_FILES} stageable files")
        target = destination / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    return count


def _materialize(files: Mapping[str, str], project: Path) -> None:
    for rel, content in files.items():
        target = project / _rel_path(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))


def _limit(text: str, limit: int = _DETAIL_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + f"...[{len(text) - limit} chars truncated]"


def _json_subset(expected: Any, actual: Any) -> bool:
    if isinstance(expected, Mapping):
        return isinstance(actual, Mapping) and all(
            key in actual and _json_subset(value, actual[key]) for key, value in expected.items()
        )
    if isinstance(expected, list):
        return (isinstance(actual, list) and len(actual) == len(expected)
                and all(_json_subset(e, a) for e, a in zip(expected, actual)))
    if isinstance(expected, bool) or isinstance(actual, bool):
        return type(expected) is type(actual) and expected == actual
    return expected == actual


def _is_infra(out: RunOutcome) -> bool:
    return bool(out.error) and out.error.startswith(("executor", "cannot start"))


def _norm_newlines(text: str) -> str:
    return text.replace("\r\n", "\n")


def _record(check_id: str, name: str, status: VerificationStatus, summary: str,
            details: Mapping[str, Any] | str | None = None,
            artifacts: Sequence[str] = ()) -> VerificationCheckRecord:
    assert status in VERIFICATION_STATUSES
    return VerificationCheckRecord(
        check_id=check_id, kind=CHECK_KIND, name=name, status=status, summary=summary,
        details=dict(details) if isinstance(details, Mapping) else details,
        artifacts=tuple(artifacts),
    )


def summarize_python_verification(checks: Sequence[VerificationCheckRecord]) -> VerificationStatus:
    """Aggregate verdict: any failure wins; ``not_run`` checks are neutral; unavailable never passes."""
    statuses = [check.status for check in checks]
    if "verified_failed" in statuses:
        return "verified_failed"
    if "verification_unavailable" in statuses:
        return "verification_unavailable"
    if "verified_passed" in statuses:
        return "verified_passed"
    return "not_run"


# --------------------------------------------------------------------------- verifier

class PythonBehavioralVerifier:
    """Runs behavioral checks against a staged copy of a Python project."""

    def __init__(
        self, executor: SandboxExecutor | None = None, *, python_executable: str | None = None,
        container_python: str = "python",
    ) -> None:
        self._executor = executor
        self._python = python_executable or sys.executable
        self._container_python = container_python

    # -- execution ---------------------------------------------------------------

    def _env(self, scratch: Path) -> dict[str, str]:
        tmp = scratch / "tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        env = {
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
            "HOME": str(tmp), "USERPROFILE": str(tmp), "TMPDIR": str(tmp), "TEMP": str(tmp),
            "TMP": str(tmp), "NO_COLOR": "1",
        }
        for key in ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "LANG"):
            if key in os.environ:
                env[key] = os.environ[key]
        return env

    def _execute(self, argv: Sequence[str], project: Path, scratch: Path, timeout: float,
                 stdin: str | None = None) -> RunOutcome:
        env = self._env(scratch)
        if self._executor is not None:
            try:
                raw = self._executor.run(
                    [self._container_python, "-I", "-B", *argv], cwd=str(project),
                    timeout=timeout, env=env, stdin=stdin,
                )
            except Exception as exc:  # executor failure is infrastructure, never a pass
                return RunOutcome(None, "", "", error=f"executor error: {type(exc).__name__}: {exc}")
            return self._coerce(raw)
        return self._run_local([self._python, "-I", "-B", *argv], project, env, timeout, stdin)

    @staticmethod
    def _coerce(raw: Any) -> RunOutcome:
        def get(name: str, default: Any = None) -> Any:
            return raw.get(name, default) if isinstance(raw, Mapping) else getattr(raw, name, default)

        code = get("exit_code")
        if code is None:
            code = get("returncode")
        return RunOutcome(
            exit_code=code if isinstance(code, int) else None,
            stdout=str(get("stdout") or "")[:_MAX_OUTPUT_CHARS],
            stderr=str(get("stderr") or "")[:_MAX_OUTPUT_CHARS],
            timed_out=bool(get("timed_out", False)),
            error=None if isinstance(code, int) or get("timed_out") else "executor returned no exit code",
        )

    @staticmethod
    def _run_local(command: list[str], project: Path, env: dict[str, str], timeout: float,
                   stdin: str | None) -> RunOutcome:
        try:
            proc = subprocess.Popen(
                command, cwd=project, env=env, stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        except OSError as exc:
            return RunOutcome(None, "", "", error=f"cannot start interpreter: {exc}")
        timed_out = False
        try:
            out, err = proc.communicate(None if stdin is None else stdin.encode("utf-8"), timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            try:
                out, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                out, err = b"", b""
        return RunOutcome(
            None if timed_out else proc.returncode,
            out.decode("utf-8", "replace")[:_MAX_OUTPUT_CHARS],
            err.decode("utf-8", "replace")[:_MAX_OUTPUT_CHARS], timed_out,
        )

    # -- staging -----------------------------------------------------------------

    @staticmethod
    def _fresh_project(scratch_root: Path, base: Path, index: int) -> tuple[Path, Path]:
        scratch = scratch_root / f"run{index}"
        project = scratch / "project"
        shutil.copytree(base, project)
        return project, scratch

    def _run_case(self, scratch_root: Path, base: Path, counter: list[int], entry: str,
                  case: CliCase, timeout: float) -> RunOutcome:
        counter[0] += 1
        project, scratch = self._fresh_project(scratch_root, base, counter[0])
        _materialize(case.files, project)
        return self._execute(["-c", _RUN_ENTRY, entry, *case.args], project, scratch, timeout, case.stdin)

    # -- public API --------------------------------------------------------------

    def verify_python_project(
        self, workspace_root: str | Path, spec: PythonBehaviorSpec, *, baseline_root: str | Path | None = None,
    ) -> list[VerificationCheckRecord]:
        """Run every applicable check on a staged copy of ``workspace_root`` (never mutated)."""
        workspace = Path(workspace_root)
        if not workspace.is_dir():
            return [_record("python_syntax_gate", "Python syntax and import gate", "verification_unavailable",
                            "workspace_root is not a directory")]
        scratch_name = tempfile.mkdtemp(prefix="hivo_pyverify_")
        try:
            scratch_root = Path(scratch_name)
            base = scratch_root / "base"
            try:
                _stage_copy(workspace, base)
            except (OSError, ValueError) as exc:
                return [_record("python_syntax_gate", "Python syntax and import gate",
                                "verification_unavailable", f"staging failed: {exc}")]
            baseline = None
            if baseline_root is not None and Path(baseline_root).is_dir():
                baseline = scratch_root / "baseline"
                try:
                    _stage_copy(Path(baseline_root), baseline)
                except (OSError, ValueError):
                    baseline = None
            counter = [0]
            ctx = _Ctx(self, scratch_root, base, baseline, counter, str(scratch_root))
            checks = [
                self._check_syntax(ctx, spec),
                self._check_existing_tests(ctx, spec),
                self._check_valid(ctx, spec),
                self._check_corrupt(ctx, spec),
            ]
            if spec.json_requested:
                checks.append(self._check_json(ctx, spec))
            return checks
        finally:
            _remove_scratch(Path(scratch_name))

    def derive_python_spec_from_prompt(
        self, prompt: str, target_files: Sequence[str], workspace_root: str | Path,
    ) -> PythonBehaviorSpec:
        return derive_python_spec_from_prompt(prompt, target_files, workspace_root)

    # -- checks ------------------------------------------------------------------

    def _scrub(self, ctx: "_Ctx", text: str) -> str:
        text = text.replace(ctx.root, "<stage>").replace(ctx.root.replace("\\", "/"), "<stage>")
        return _limit(redact_sensitive_text(text))

    def _case_details(self, ctx: "_Ctx", case: CliCase, out: RunOutcome, problems: list[str]) -> JsonObject:
        return {
            "label": case.label, "args": list(case.args), "exit_code": out.exit_code,
            "timed_out": out.timed_out, "stdout": self._scrub(ctx, out.stdout),
            "stderr": self._scrub(ctx, out.stderr), "problems": list(problems),
        }

    def _check_syntax(self, ctx: "_Ctx", spec: PythonBehaviorSpec) -> VerificationCheckRecord:
        cid, name = "python_syntax_gate", "Python syntax and import gate"
        try:
            targets = [_rel_path(t) for t in spec.target_files if str(t).endswith(".py")]
        except ValueError as exc:
            return _record(cid, name, "verified_failed", str(exc))
        if not targets:
            targets = [p.relative_to(ctx.base).as_posix() for p in _iter_files(ctx.base) if p.suffix == ".py"]
        if not targets:
            return _record(cid, name, "not_run", "no Python files to check")
        files: list[JsonObject] = []
        failed = unavailable = False
        for rel in sorted(set(targets)):
            entry: JsonObject = {"path": rel}
            path = ctx.base / rel
            if not path.is_file():
                entry["problem"] = "file is missing"
                failed = True
            else:
                try:
                    ast.parse(path.read_bytes(), filename=rel)
                except SyntaxError as exc:
                    entry["problem"] = f"SyntaxError line {exc.lineno}: {exc.msg}"
                    failed = True
                except (ValueError, RecursionError) as exc:
                    entry["problem"] = f"unparseable: {exc}"
                    failed = True
                else:
                    if Path(rel).name not in _IMPORT_GATE_SKIP:
                        out = ctx.verifier._import_gate(ctx, rel, spec.case_timeout)
                        if out.error:
                            entry["import_error"] = out.error
                            unavailable = True
                        elif out.timed_out or out.exit_code not in (0, None):
                            entry["problem"] = "import failed: " + self._scrub(ctx, out.stderr or out.stdout)
                            failed = True
            files.append(entry)
        if failed:
            status, summary = "verified_failed", "syntax/import gate failed"
        elif unavailable:
            status, summary = "verification_unavailable", "import gate could not execute"
        else:
            status, summary = "verified_passed", f"{len(files)} Python file(s) parse and import"
        return _record(cid, name, status, summary, {"files": files}, sorted(set(targets)))

    def _import_gate(self, ctx: "_Ctx", rel: str, timeout: float) -> RunOutcome:
        ctx.counter[0] += 1
        project, scratch = self._fresh_project(ctx.scratch_root, ctx.base, ctx.counter[0])
        return self._execute(["-c", _IMPORT_GATE, rel], project, scratch, timeout)

    def _check_existing_tests(self, ctx: "_Ctx", spec: PythonBehaviorSpec) -> VerificationCheckRecord:
        cid, name = "python_existing_tests", "Existing project tests"
        if not spec.run_existing_tests:
            return _record(cid, name, "not_run", "existing-test run disabled by spec")
        tests = [p for p in _iter_files(ctx.base)
                 if p.suffix == ".py" and (p.name.startswith("test") or p.stem.endswith("_test"))]
        if not tests:
            return _record(cid, name, "not_run", "no existing tests found")
        dirs = sorted({p.parent.relative_to(ctx.base).as_posix() for p in tests})[:20]
        use_pytest = self._uses_pytest(ctx.base, tests)
        ctx.counter[0] += 1
        project, scratch = self._fresh_project(ctx.scratch_root, ctx.base, ctx.counter[0])
        argv = ["-c", _PYTEST_RUN, *dirs] if use_pytest else ["-c", _UNITTEST_RUN, *dirs]
        out = self._execute(argv, project, scratch, spec.test_timeout)
        framework = "pytest" if use_pytest else "unittest"
        details = {"framework": framework, "exit_code": out.exit_code, "timed_out": out.timed_out,
                   "output": self._scrub(ctx, (out.stdout + "\n" + out.stderr).strip())}
        if out.error:
            return _record(cid, name, "verification_unavailable", out.error, details)
        if out.timed_out:
            return _record(cid, name, "verified_failed", f"{framework} suite timed out", details)
        if use_pytest and "No module named" in out.stderr and "pytest" in out.stderr:
            return _record(cid, name, "verification_unavailable", "pytest is not installed", details)
        if out.exit_code == 0:
            return _record(cid, name, "verified_passed", f"{framework} suite passed", details)
        if out.exit_code == 5:
            return _record(cid, name, "not_run", f"{framework} collected no tests", details)
        return _record(cid, name, "verified_failed", f"{framework} suite failed (exit {out.exit_code})", details)

    @staticmethod
    def _uses_pytest(base: Path, tests: Sequence[Path]) -> bool:
        if any((base / marker).is_file() for marker in ("pytest.ini", "conftest.py")):
            return True
        for marker in ("pyproject.toml", "tox.ini", "setup.cfg"):
            path = base / marker
            if path.is_file() and re.search(r"\[(tool\.)?pytest", path.read_text("utf-8", "replace")):
                return True
        return any(re.search(r"^\s*(import|from)\s+pytest\b", p.read_text("utf-8", "replace"), re.M)
                   for p in tests)

    def _entry(self, ctx: "_Ctx", spec: PythonBehaviorSpec, cid: str, name: str):
        """Return (entry, None) or (None, failing/unavailable record)."""
        if not spec.entrypoint:
            return None, _record(cid, name, "verification_unavailable", "no CLI entrypoint identified")
        try:
            entry = _rel_path(spec.entrypoint)
        except ValueError as exc:
            return None, _record(cid, name, "verified_failed", str(exc))
        path = ctx.base / entry
        if not (path.is_file() or (path / "__main__.py").is_file()):
            return None, _record(cid, name, "verified_failed", f"entrypoint {entry} does not exist")
        return entry, None

    def _run_checked(self, ctx: "_Ctx", spec: PythonBehaviorSpec, entry: str, case: CliCase):
        try:
            return self._run_case(ctx.scratch_root, ctx.base, ctx.counter, entry, case, spec.case_timeout)
        except (ValueError, OSError) as exc:
            return RunOutcome(None, "", "", error=f"case setup failed: {exc}")

    def _common_problems(self, out: RunOutcome) -> list[str]:
        if out.error:
            return [out.error]
        if out.timed_out:
            return ["timed out"]
        return []

    def _check_valid(self, ctx: "_Ctx", spec: PythonBehaviorSpec) -> VerificationCheckRecord:
        cid, name = "python_cli_valid", "CLI valid-input behavior"
        entry, bad = self._entry(ctx, spec, cid, name)
        if bad:
            return bad
        if not spec.valid_cases:
            return _record(cid, name, "verification_unavailable", "no valid-input case specified")
        results, failed, unavailable = [], False, False
        for case in spec.valid_cases:
            out = self._run_checked(ctx, spec, entry, case)
            problems = self._common_problems(out) or self._valid_problems(spec, case, out)
            infra = _is_infra(out)
            unavailable = unavailable or infra
            failed = failed or (bool(problems) and not infra)
            results.append(self._case_details(ctx, case, out, problems))
        return self._finish(cid, name, results, failed, unavailable, "valid-input case(s)")

    def _valid_problems(self, spec: PythonBehaviorSpec, case: CliCase, out: RunOutcome) -> list[str]:
        problems: list[str] = []
        if out.exit_code != 0:
            problems.append(f"expected exit 0, got {out.exit_code}")
        if TRACEBACK_MARKER in out.stderr or TRACEBACK_MARKER in out.stdout:
            problems.append("unhandled traceback in output")
        if not spec.allow_empty_stdout and not out.stdout.strip() and not case.stdout_contains:
            problems.append("stdout is empty")
        problems.extend(self._expectation_problems(case, out))
        return problems

    def _expectation_problems(self, case: CliCase, out: RunOutcome) -> list[str]:
        problems = [f"stdout lacks {needle!r}" for needle in case.stdout_contains if needle not in out.stdout]
        problems += [f"stderr lacks {needle!r}" for needle in case.stderr_contains if needle not in out.stderr]
        if case.stdout_exact is not None and _norm_newlines(out.stdout) != _norm_newlines(case.stdout_exact):
            problems.append("stdout differs from the exact expected text")
        if case.expected_json is not None or case.expected_json_keys:
            try:
                parsed = json.loads(out.stdout)
            except ValueError as exc:
                problems.append(f"stdout is not valid JSON: {exc}")
            else:
                if case.expected_json is not None and not _json_subset(case.expected_json, parsed):
                    problems.append("JSON stdout does not contain the expected structure")
                for key in case.expected_json_keys:
                    if not isinstance(parsed, Mapping) or key not in parsed:
                        problems.append(f"JSON stdout lacks key {key!r}")
        return problems

    def _check_corrupt(self, ctx: "_Ctx", spec: PythonBehaviorSpec) -> VerificationCheckRecord:
        cid, name = "python_cli_corrupt", "CLI malformed-input boundary"
        entry, bad = self._entry(ctx, spec, cid, name)
        if not spec.corrupt_cases and not spec.corrupt_required:
            return _record(cid, name, "not_run", "no malformed-input case specified")
        if bad:
            return bad
        if not spec.corrupt_cases:
            return _record(cid, name, "verification_unavailable", "malformed-input case required but none derivable")
        results, failed, unavailable = [], False, False
        for case in spec.corrupt_cases:
            out = self._run_checked(ctx, spec, entry, case)
            problems = self._common_problems(out)
            if not problems:
                if out.exit_code == 0:
                    problems.append("malformed input was accepted with exit 0")
                if spec.require_clean_errors and (TRACEBACK_MARKER in out.stderr or TRACEBACK_MARKER in out.stdout):
                    problems.append("raw unhandled traceback instead of a clean CLI error")
                if (spec.require_clean_errors and spec.require_error_message
                        and not (out.stderr.strip() or out.stdout.strip())):
                    problems.append("no error message was reported")
                problems.extend(self._expectation_problems(case, out))
            infra = _is_infra(out)
            unavailable = unavailable or infra
            failed = failed or (bool(problems) and not infra)
            results.append(self._case_details(ctx, case, out, problems))
        return self._finish(cid, name, results, failed, unavailable, "malformed-input case(s)")

    def _check_json(self, ctx: "_Ctx", spec: PythonBehaviorSpec) -> VerificationCheckRecord:
        cid, name = "python_json_brownfield", "Brownfield --json addition with legacy preservation"
        entry, bad = self._entry(ctx, spec, cid, name)
        if bad:
            return bad
        json_cases = spec.json_cases or tuple(
            CliCase(label=f"{c.label} {spec.json_flag}".strip(), args=(*c.args, spec.json_flag), stdin=c.stdin,
                    files=c.files, expected_json=c.expected_json, expected_json_keys=c.expected_json_keys)
            for c in spec.valid_cases)
        legacy_cases = spec.legacy_cases or spec.valid_cases
        if not json_cases or not legacy_cases:
            return _record(cid, name, "verification_unavailable", "no valid case to derive --json/legacy runs from")
        results: list[JsonObject] = []
        failed = unavailable = False
        for case in json_cases:
            out = self._run_checked(ctx, spec, entry, case)
            problems = self._common_problems(out)
            if not problems:
                if out.exit_code != 0:
                    problems.append(f"{spec.json_flag} run expected exit 0, got {out.exit_code}")
                try:
                    parsed = json.loads(out.stdout)
                except ValueError as exc:
                    problems.append(f"{spec.json_flag} stdout is not valid JSON: {exc}")
                else:
                    if parsed in (None, "", [], {}) and case.expected_json is None and not case.expected_json_keys:
                        problems.append(f"{spec.json_flag} stdout JSON carries no data")
                problems.extend(self._expectation_problems(case, out))
            infra = _is_infra(out)
            unavailable = unavailable or infra
            failed = failed or (bool(problems) and not infra)
            results.append({"leg": "json", **self._case_details(ctx, case, out, problems)})
        for case in legacy_cases:
            if spec.json_flag in case.args:
                continue
            out = self._run_checked(ctx, spec, entry, case)
            problems = self._common_problems(out)
            if not problems:
                problems = self._valid_problems(spec, case, out)
                if spec.legacy_not_json and out.stdout.strip() and self._is_json(out.stdout):
                    problems.append("legacy mode now emits JSON instead of the human-readable output")
                baseline_text = self._baseline_stdout(ctx, spec, entry, case)
                if baseline_text is not None and _norm_newlines(baseline_text) != _norm_newlines(out.stdout):
                    problems.append("legacy stdout differs from the pre-change baseline")
            infra = _is_infra(out)
            unavailable = unavailable or infra
            failed = failed or (bool(problems) and not infra)
            results.append({"leg": "legacy", **self._case_details(ctx, case, out, problems)})
        return self._finish(cid, name, results, failed, unavailable, "--json and legacy run(s)")

    @staticmethod
    def _is_json(text: str) -> bool:
        try:
            parsed = json.loads(text)
        except ValueError:
            return False
        return isinstance(parsed, (dict, list))

    def _baseline_stdout(self, ctx: "_Ctx", spec: PythonBehaviorSpec, entry: str, case: CliCase) -> str | None:
        if ctx.baseline is None:
            return None
        try:
            out = self._run_case(ctx.scratch_root, ctx.baseline, ctx.counter, entry, case, spec.case_timeout)
        except (ValueError, OSError):
            return None
        return out.stdout if out.exit_code == 0 and not out.timed_out else None

    @staticmethod
    def _finish(cid: str, name: str, results: list[Any], failed: bool, unavailable: bool,
                noun: str) -> VerificationCheckRecord:
        if failed:
            status, summary = "verified_failed", f"{noun} failed"
        elif unavailable:
            status, summary = "verification_unavailable", f"{noun} could not execute"
        else:
            status, summary = "verified_passed", f"{len(results)} {noun} passed"
        return _record(cid, name, status, summary, {"cases": results})


@dataclass(frozen=True)
class _Ctx:
    verifier: PythonBehavioralVerifier
    scratch_root: Path
    base: Path
    baseline: Path | None
    counter: list[int]
    root: str


# --------------------------------------------------------------------------- derivation

_JSON_REQUEST = re.compile(
    r"(?<![\w-])--json\b|\bjson\s+(?:output|flag|format|mode|option)\b|\b(?:output|print|emit|as|in)\s+json\b",
    re.IGNORECASE,
)
_ERROR_REQUEST = re.compile(
    r"\b(?:invalid|malformed|corrupt\w*|bad|missing|error|errors|fail\w*|reject\w*|handle\w*|"
    r"non-?zero|exit code|nonexistent|not found|graceful\w*)\b", re.IGNORECASE)
_QUOTED_OUTPUT = re.compile(
    r"\b(?:prints?|outputs?|displays?|shows?|says?|writes?)\s+[\"'`]([^\"'`\n]{1,80})[\"'`]", re.IGNORECASE)
_FILE_HINT = re.compile(r"file|path|input|csv|data|source|config", re.IGNORECASE)
_MAIN_NAMES = ("main.py", "cli.py", "app.py", "__main__.py")


def _positional_dest(args: Sequence[str]) -> bool:
    return bool(args) and not args[0].startswith("-")


def _introspect_argparse(source: str) -> dict[str, Any]:
    info: dict[str, Any] = {"argparse": False, "positionals": [], "options": []}
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return info
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] + ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
            if any(n and n.split(".")[0] == "argparse" for n in names):
                info["argparse"] = True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "add_argument":
            args = [a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
            kwargs = {k.arg: k.value for k in node.keywords if k.arg}
            kind = kwargs["type"].id if isinstance(kwargs.get("type"), ast.Name) else "str"
            action = kwargs["action"].value if isinstance(kwargs.get("action"), ast.Constant) else None
            required = isinstance(kwargs.get("required"), ast.Constant) and kwargs["required"].value is True
            entry = {"names": args, "type": kind, "action": action, "required": required}
            if _positional_dest(args):
                optional = isinstance(kwargs.get("nargs"), ast.Constant) and kwargs["nargs"].value in ("?", "*")
                if not optional:
                    info["positionals"].append(entry)
            elif args:
                info["options"].append(entry)
    return info


def _find_entrypoint(workspace: Path, targets: Sequence[str]) -> str | None:
    candidates = [t for t in targets if t.endswith(".py")]
    for name in _MAIN_NAMES:
        for target in candidates:
            if PurePosixPath(target).name == name and (workspace / target).is_file():
                return target
        if (workspace / name).is_file():
            return name
    pool = candidates + [p.relative_to(workspace).as_posix() for p in _iter_files(workspace)
                         if p.suffix == ".py" and len(p.relative_to(workspace).parts) == 1]
    for rel in pool:
        path = workspace / rel
        if path.is_file() and "__name__" in (text := path.read_text("utf-8", "replace")) and "__main__" in text:
            return rel
    return None


def _fixture_kind(prompt: str) -> str:
    lowered = prompt.lower()
    if "csv" in lowered:
        return "csv"
    if re.search(r"\bjson\s+(?:object\s+)?(?:file|input|document|data|config|path)\b|(?<![\w-])[\w./-]+\.json\b", lowered):
        return "json"
    return "txt"


_FIXTURES = {
    "csv": ("hivo_valid.csv", "name,value\nalpha,1\nbeta,2\n", "hivo_corrupt.csv",
            "\x00\x01garbage,\"unterminated\n,,,\n"),
    "json": ("hivo_valid.json", '{"items": [1, 2, 3]}\n', "hivo_corrupt.json", '{"items": [1, 2,'),
    "txt": ("hivo_valid.txt", "alpha\nbeta\n", "hivo_corrupt.txt", None),
}


def derive_python_spec_from_prompt(
    prompt: str, target_files: Sequence[str], workspace_root: str | Path,
) -> PythonBehaviorSpec:
    """Best-effort spec from the request text plus static inspection of the candidate CLI."""
    workspace = Path(workspace_root)
    targets: list[str] = []
    for target in target_files:
        try:
            targets.append(_rel_path(target))
        except ValueError:
            continue
    entry = _find_entrypoint(workspace, targets) if workspace.is_dir() else None
    info: dict[str, Any] = {"argparse": False, "positionals": [], "options": []}
    if entry and (workspace / entry).is_file():
        info = _introspect_argparse((workspace / entry).read_text("utf-8", "replace"))

    json_requested = bool(_JSON_REQUEST.search(prompt))
    wants_errors = bool(_ERROR_REQUEST.search(prompt))
    kind = _fixture_kind(prompt)
    valid_name, valid_text, corrupt_name, corrupt_text = _FIXTURES[kind]
    file_like = [p for p in info["positionals"] if _FILE_HINT.search(" ".join(p["names"]))]
    file_hinted = bool(file_like) or (not info["positionals"] and bool(re.search(
        r"\b(?:file|csv|path)\b", prompt, re.IGNORECASE)))
    numeric_cli_hinted = not file_hinted and not info["positionals"] and bool(re.search(
        r"\b(?:integers?|numbers?|numeric)\b[^\n]{0,40}\b(?:command-?line\s+)?(?:arguments?|args)\b",
        prompt,
        re.IGNORECASE,
    ))

    def build_args(file_value: str | None, number_value: str) -> tuple[str, ...]:
        args: list[str] = []
        for pos in info["positionals"]:
            if pos in file_like and file_value is not None:
                args.append(file_value)
            elif pos["type"] in ("int", "float"):
                args.append(number_value)
            else:
                args.append(file_value if file_value is not None and file_hinted and not file_like else "sample")
        for opt in info["options"]:
            if opt["required"]:
                args.append(opt["names"][0])
                if opt["action"] not in ("store_true", "store_false"):
                    args.append(number_value if opt["type"] in ("int", "float") else "sample")
        if not info["positionals"] and file_hinted and file_value is not None:
            args.append(file_value)
        elif numeric_cli_hinted:
            args.extend(("3", "4") if number_value.isdigit() else (number_value,))
        return tuple(args)

    valid_files = {valid_name: valid_text} if file_hinted else {}
    outputs = tuple(
        m.group(1)
        for m in _QUOTED_OUTPUT.finditer(prompt)
        if not re.search(r"<[A-Za-z_][\w-]*>", m.group(1))
    )
    valid = CliCase(label="valid input", args=build_args(valid_name if file_hinted else None, "3"),
                    files=valid_files, stdout_contains=outputs)

    corrupt: list[CliCase] = []
    if file_hinted:
        corrupt.append(CliCase(label="missing input file", args=build_args("hivo_missing_input.dat", "1")))
        if corrupt_text is not None:
            corrupt.append(CliCase(label="malformed input file", args=build_args(corrupt_name, "1"),
                                   files={corrupt_name: corrupt_text}))
    numeric = [p for p in info["positionals"] + info["options"] if p["type"] in ("int", "float")]
    if numeric or numeric_cli_hinted:
        corrupt.append(CliCase(label="non-numeric value", args=build_args(valid_name if file_hinted else None, "abc"),
                               files=valid_files))
    if numeric_cli_hinted:
        corrupt.append(CliCase(label="missing numeric arguments", args=()))
    if info["argparse"]:
        corrupt.append(CliCase(label="unknown flag", args=(*valid.args, "--hivo-no-such-flag"), files=valid_files))

    return PythonBehaviorSpec(
        target_files=tuple(targets), entrypoint=entry,
        valid_cases=(valid,) if entry else (), corrupt_cases=tuple(corrupt) if entry else (),
        corrupt_required=wants_errors, json_requested=json_requested,
    )
