"""Offline audit of Docker's staged mount and Python brownfield verification."""

import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hivo.desktop.docker_sandbox import DEFAULT_IMAGE, IsolatedDockerSandbox
from hivo.desktop.python_verifier import CliCase, PythonBehavioralVerifier, PythonBehaviorSpec


_REPORT = Path("report.py")
_NOTES = Path("untracked.txt")
_TEMPLATE = Path(".env.example")
_GENERATED = Path("generated.txt")

_DIRTY_SOURCE = textwrap.dedent('''\
    import argparse
    import json
    from pathlib import Path

    def main():
        parser = argparse.ArgumentParser()
        parser.add_argument("notes")
        parser.add_argument("--json", action="store_true")
        args = parser.parse_args()
        notes = Path(args.notes)
        try:
            count = int(notes.read_bytes())
        except (OSError, ValueError):
            parser.exit(2, "error: expected an integer\\n")
        notes.write_bytes(b"changed by CLI\\n")
        Path("generated.txt").write_bytes(b"made by CLI\\n")
        print(json.dumps({"count": count}) if args.json else f"Count: {count}")

    if __name__ == "__main__":
        main()
''').encode("ascii")
_CLEAN_SOURCE = _DIRTY_SOURCE.replace(
    b'    parser.add_argument("--json", action="store_true")\n', b"",
).replace(
    b'    print(json.dumps({"count": count}) if args.json else f"Count: {count}")',
    b'    print(f"Count: {count}")',
)


def _file_bytes(root: Path) -> dict[Path, bytes]:
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


class DockerAndPythonVerifierAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory(prefix=".hivo-verifier-audit-", dir=".")
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name).resolve()
        self.workspace_root = self.root / "workspace"
        self.workspace_root.mkdir()
        self.staging_root = self.root / "container staging"
        self.mounts = []
        self.sandbox = IsolatedDockerSandbox(runner=self._docker_runner, staging_root=self.staging_root)
        self.public_files = {
            _REPORT: _DIRTY_SOURCE.replace(b"\n", b"\r\n"),
            _NOTES: b"  9 \r\n",
            _TEMPLATE: b"# Caf\xc3\xa9 template\r\nDEMO_MODE=\r\n",
        }
        (self.workspace_root / _REPORT).write_bytes(_CLEAN_SOURCE)
        self._git("init", "--quiet", "--template=")
        self._git("add", "--", _REPORT.name)

        secrets = {
            folder / name: f"inert fixture for {name}\r\n".encode("ascii")
            for folder in (Path("."), Path("config"))
            for name in (".env", ".env.local", "id_rsa", "secret.pem")
        }
        for rel, data in (self.public_files | secrets).items():
            path = self.workspace_root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.assertEqual(self._git("ls-files", "--modified", "-z", "--", _REPORT.name), b"report.py\0")
        self.assertEqual(
            self._git("ls-files", "--others", "-z", "--", _NOTES.name), b"untracked.txt\0",
        )
        self.workspace_before = _file_bytes(self.workspace_root)

    def _git(self, *args: str) -> bytes:
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        return subprocess.run(
            ["git", "--no-pager", "-c", "core.autocrlf=false", *args],
            cwd=self.workspace_root, env=env, capture_output=True, check=True, timeout=10,
        ).stdout

    def _docker_runner(self, argv, **kwargs):
        if argv[:2] == ["docker", "info"]:
            return subprocess.CompletedProcess(argv, 0, b"27.0.1\n", b"")
        self.assertEqual(argv[:2], ["docker", "run"])
        source, separator, extra = argv[argv.index("-v") + 1].rpartition(":/workspace:rw")
        self.assertEqual((separator, extra), (":/workspace:rw", ""))
        staged = Path(source).resolve()
        self.assertTrue(staged.is_relative_to(self.staging_root), staged)
        before = _file_bytes(staged)
        # Substitute only the Docker CLI; the fixture actually runs inside the staged mount.
        python, *args = argv[argv.index(DEFAULT_IMAGE) + 1:]
        self.assertEqual(python, "python")
        result = subprocess.run([sys.executable, *args], cwd=staged, **kwargs)
        self.mounts.append((staged, before, _file_bytes(staged)))
        return result

    def _run_in_sandbox(self, command, *, cwd, timeout, env, stdin):
        return self.sandbox.run_in_container(
            Path(cwd), list(command), timeout_sec=timeout,
            stdin_bytes=None if stdin is None else stdin.encode("utf-8"),
        )

    def test_docker_mount_excludes_secrets_and_keeps_live_files_byte_identical(self) -> None:
        result = self.sandbox.run_in_container(
            self.workspace_root, ["python", "-I", "-B", _REPORT.name, _NOTES.name],
        )
        self.assertEqual((result.available, result.exit_code), (True, 0), result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["Count: 9"])
        [(staged, before, after)] = self.mounts
        self.assertEqual(before, self.public_files)
        self.assertEqual(after, before | {_NOTES: b"changed by CLI\n", _GENERATED: b"made by CLI\n"})
        self.assertFalse(staged.exists())
        self.assertEqual(_file_bytes(self.workspace_root), self.workspace_before)

    def test_python_verifier_uses_fresh_secret_free_mounts_for_brownfield_cases(self) -> None:
        legacy = CliCase(args=(_NOTES.name,), stdout_exact="Count: 9\n")
        spec = PythonBehaviorSpec(
            target_files=(_REPORT.name,), entrypoint=_REPORT.name,
            valid_cases=(legacy,),
            corrupt_cases=(CliCase(
                args=("invalid.txt",), files={"invalid.txt": "not an integer\n"},
                stderr_contains=("error: expected an integer",),
            ),),
            corrupt_required=True, run_existing_tests=False, json_requested=True,
            json_cases=(CliCase(args=("--json", _NOTES.name), expected_json={"count": 9}),),
            legacy_cases=(legacy,),
        )
        verifier = PythonBehavioralVerifier(executor=SimpleNamespace(run=self._run_in_sandbox))
        with patch.object(tempfile, "tempdir", str(self.root)):
            checks = {check.check_id: check for check in verifier.verify_python_project(self.workspace_root, spec)}

        for check_id in ("python_syntax_gate", "python_cli_valid", "python_cli_corrupt", "python_json_brownfield"):
            with self.subTest(check=check_id):
                self.assertEqual(checks[check_id].status, "verified_passed", checks[check_id].details)
        self.assertEqual(checks["python_cli_corrupt"].details["cases"][0]["exit_code"], 2)
        self.assertCountEqual(
            [before for _, before, _ in self.mounts],
            [self.public_files] * 4 + [self.public_files | {Path("invalid.txt"): b"not an integer\n"}],
        )
        for staged, _, _ in self.mounts:
            self.assertFalse(staged.exists())
        self.assertEqual(_file_bytes(self.workspace_root), self.workspace_before)


if __name__ == "__main__":
    unittest.main()
