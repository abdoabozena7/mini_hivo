import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from hivo.desktop.docker_sandbox import (
    ContainerExecResult,
    DockerUnavailableError,
    IsolatedDockerSandbox,
    probe_docker_status,
    stage_workspace_copy,
)
from hivo.desktop.protocol import VERIFICATION_STATUSES


def completed(argv, code=0, out=b"", err=b""):
    return subprocess.CompletedProcess(argv, code, out, err)


class FakeDocker:
    """Scripted subprocess.run replacement recording every call."""

    def __init__(self, *, info=None, run=None):
        self.calls = []
        self.info = info or (lambda argv: completed(argv, 0, b"27.0.1\n"))
        self.run = run or (lambda argv: completed(argv, 0, b"ok\n"))
        self.run_workspace_snapshot = None

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        verb = argv[1]
        if verb == "info":
            return self.info(argv)
        if verb == "run":
            mount = argv[argv.index("-v") + 1]
            staged = Path(mount.rsplit(":/workspace:rw", 1)[0])
            self.run_workspace_snapshot = sorted(
                p.relative_to(staged).as_posix() for p in staged.rglob("*") if p.is_file()
            )
            self.staged = staged
            return self.run(argv)
        return completed(argv)

    def verbs(self):
        return [argv[1] for argv, _ in self.calls]


def make_workspace(root: Path) -> Path:
    ws = root / "project"
    (ws / "pkg").mkdir(parents=True)
    (ws / ".git" / "objects").mkdir(parents=True)
    (ws / ".git" / "objects" / "blob").write_text("x")
    (ws / "pkg" / "mod.py").write_text("dirty = True\n")
    (ws / "untracked.txt").write_text("brownfield\n")
    (ws / "pyproject.toml").write_text("[project]\nname='p'\n")
    (ws / ".env").write_text("API_KEY=secret\n")
    (ws / ".env.local").write_text("API_KEY=secret2\n")
    (ws / ".env.example").write_text("API_KEY=\n")
    (ws / "deploy.pem").write_text("-----BEGIN-----")
    return ws


class ProbeTests(unittest.TestCase):
    def test_available_reports_version_and_never_reads_stdin(self):
        fake = FakeDocker()
        status = probe_docker_status(2.5, fake)
        self.assertTrue(status.available)
        self.assertEqual(status.server_version, "27.0.1")
        argv, kwargs = fake.calls[0]
        self.assertEqual(argv, ["docker", "info", "--format", "{{.ServerVersion}}"])
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["timeout"], 2.5)
        self.assertFalse(kwargs["shell"])

    def test_unavailable_variants(self):
        def raiser(exc):
            def run(argv, **kwargs):
                raise exc
            return run

        cases = [
            raiser(FileNotFoundError("docker")),
            raiser(subprocess.TimeoutExpired("docker", 4.0)),
            raiser(PermissionError("denied")),
            lambda argv, **kw: completed(argv, 1, b"", b"Cannot connect to the Docker daemon\nmore"),
            lambda argv, **kw: completed(argv, 0, b"", b""),
        ]
        for runner in cases:
            status = probe_docker_status(1.0, runner)
            self.assertFalse(status.available)
            self.assertIsNone(status.server_version)
            self.assertTrue(status.detail)

    def test_daemon_error_detail_is_first_stderr_line(self):
        runner = lambda argv, **kw: completed(argv, 1, b"", b"Cannot connect to the Docker daemon\nmore")
        self.assertEqual(probe_docker_status(1.0, runner).detail, "Cannot connect to the Docker daemon")


class StagingTests(unittest.TestCase):
    def test_copies_dirty_and_untracked_files_but_not_secrets_or_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = make_workspace(Path(tmp))
            staged = stage_workspace_copy(ws, Path(tmp) / "staging")
            files = sorted(p.relative_to(staged).as_posix() for p in staged.rglob("*") if p.is_file())
            self.assertEqual(
                files, [".env.example", "pkg/mod.py", "pyproject.toml", "untracked.txt"],
            )
            self.assertEqual((staged / "pkg" / "mod.py").read_text(), "dirty = True\n")
            self.assertTrue((ws / ".env").exists())

    def test_staged_copy_is_independent_of_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = make_workspace(Path(tmp))
            staged = stage_workspace_copy(ws, Path(tmp) / "staging")
            (staged / "pkg" / "mod.py").write_text("mutated\n")
            (staged / "new.txt").write_text("new")
            self.assertEqual((ws / "pkg" / "mod.py").read_text(), "dirty = True\n")
            self.assertFalse((ws / "new.txt").exists())

    def test_each_stage_is_a_fresh_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = make_workspace(Path(tmp))
            first = stage_workspace_copy(ws, Path(tmp) / "staging")
            second = stage_workspace_copy(ws, Path(tmp) / "staging")
            self.assertNotEqual(first, second)

    def test_staging_inside_workspace_is_not_recursively_copied(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = make_workspace(Path(tmp))
            inside = ws / ".staging"
            first = stage_workspace_copy(ws, inside)
            second = stage_workspace_copy(ws, inside)
            self.assertFalse(any(".staging" in p.relative_to(second).parts for p in second.rglob("*")))
            self.assertTrue(first.exists())

    def test_staging_root_cannot_contain_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = make_workspace(Path(tmp))
            with self.assertRaises(ValueError):
                stage_workspace_copy(ws, Path(tmp))
            with self.assertRaises(ValueError):
                stage_workspace_copy(ws, ws)

    @unittest.skipUnless(os.name == "nt", "NTFS junctions are Windows-only")
    def test_directory_junctions_are_not_traversed_or_copied(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = make_workspace(Path(tmp))
            outside = Path(tmp) / "outside"
            outside.mkdir()
            (outside / "outside_secret.txt").write_text("host data")
            junction = ws / "linked"
            made = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
                capture_output=True, check=False,
            )
            if made.returncode != 0:
                self.skipTest("junction creation unavailable")
            (ws / ".git-credentials").write_text("https://user:token@example.com")
            (ws / "terraform.tfstate").write_text("{}")
            staged = stage_workspace_copy(ws, Path(tmp) / "staging")
            files = sorted(p.relative_to(staged).as_posix() for p in staged.rglob("*") if p.is_file())
            self.assertNotIn("outside_secret.txt", {Path(name).name for name in files})
            self.assertFalse((staged / "linked").exists())
            self.assertEqual(
                files, [".env.example", "pkg/mod.py", "pyproject.toml", "untracked.txt"],
            )
            self.assertTrue((outside / "outside_secret.txt").exists())

    def test_symlinks_are_not_followed(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = make_workspace(Path(tmp))
            outside = Path(tmp) / "outside.txt"
            outside.write_text("host data")
            try:
                (ws / "link.txt").symlink_to(outside)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks unavailable")
            staged = stage_workspace_copy(ws, Path(tmp) / "staging")
            self.assertFalse((staged / "link.txt").exists())


class RunInContainerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ws = make_workspace(self.root)

    def test_exact_isolation_flags_and_mount(self):
        fake = FakeDocker()
        sandbox = IsolatedDockerSandbox(runner=fake, staging_root=self.root / "staging")
        result = sandbox.run_in_container(self.ws, ["python", "-m", "unittest"], timeout_sec=9.0)

        run_argv, run_kwargs = next(c for c in fake.calls if c[0][1] == "run")
        mount = run_argv[run_argv.index("-v") + 1]
        self.assertTrue(mount.endswith(":/workspace:rw"))
        self.assertNotEqual(Path(mount.rsplit(":/workspace:rw", 1)[0]).resolve(), self.ws.resolve())
        name = run_argv[run_argv.index("--name") + 1]
        self.assertEqual(
            run_argv,
            [
                "docker", "run", "--rm", "-i", "--name", name, "--network", "none",
                "--cpus", "1", "--memory", "512m", "--pids-limit", "64",
                "--security-opt", "no-new-privileges", "-v", mount, "-w", "/workspace",
                "python:3.12-slim", "python", "-m", "unittest",
            ],
        )
        self.assertFalse(run_kwargs["shell"])
        self.assertEqual(run_kwargs["timeout"], 9.0)
        self.assertIs(run_kwargs["stdin"], subprocess.DEVNULL)
        self.assertTrue(result.available)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.stdout, "ok\n")
        self.assertFalse(result.timed_out)

    def test_host_environment_is_scrubbed(self):
        import os
        os.environ["HIVO_TEST_SECRET_TOKEN"] = "leak"
        self.addCleanup(os.environ.pop, "HIVO_TEST_SECRET_TOKEN", None)
        fake = FakeDocker()
        IsolatedDockerSandbox(runner=fake, staging_root=self.root / "s").run_in_container(self.ws, ["true"])
        for _, kwargs in fake.calls:
            self.assertNotIn("HIVO_TEST_SECRET_TOKEN", kwargs["env"])

    def test_stdin_bytes_are_passed_as_input(self):
        fake = FakeDocker()
        IsolatedDockerSandbox(runner=fake, staging_root=self.root / "s").run_in_container(
            self.ws, ["cat"], stdin_bytes=b"hello",
        )
        run_kwargs = next(c for c in fake.calls if c[0][1] == "run")[1]
        self.assertEqual(run_kwargs["input"], b"hello")
        self.assertNotIn("stdin", run_kwargs)

    def test_container_sees_brownfield_files_without_secrets_and_host_is_untouched(self):
        def run(argv):
            (fake.staged / "pkg" / "mod.py").write_text("changed in container\n")
            (fake.staged / "artifact.txt").write_text("x")
            return completed(argv)

        fake = FakeDocker(run=run)
        IsolatedDockerSandbox(runner=fake, staging_root=self.root / "s").run_in_container(self.ws, ["true"])
        self.assertEqual(
            fake.run_workspace_snapshot,
            [".env.example", "pkg/mod.py", "pyproject.toml", "untracked.txt"],
        )
        self.assertEqual((self.ws / "pkg" / "mod.py").read_text(), "dirty = True\n")
        self.assertFalse((self.ws / "artifact.txt").exists())
        self.assertFalse(fake.staged.exists(), "staged copy must be discarded")

    def test_timeout_kills_container_by_name_and_reports_timed_out(self):
        def run(argv):
            raise subprocess.TimeoutExpired(argv, 1.0, output=b"partial", stderr=None)

        fake = FakeDocker(run=run)
        result = IsolatedDockerSandbox(runner=fake, staging_root=self.root / "s").run_in_container(
            self.ws, ["sleep", "99"], timeout_sec=1.0,
        )
        self.assertTrue(result.timed_out)
        self.assertTrue(result.available)
        self.assertIsNone(result.exit_code)
        self.assertEqual(result.stdout, "partial")
        run_argv = next(c for c in fake.calls if c[0][1] == "run")[0]
        name = run_argv[run_argv.index("--name") + 1]
        kill = [argv for argv, _ in fake.calls if argv[1] == "kill"]
        self.assertEqual(kill, [["docker", "kill", name]])
        self.assertEqual(result.container_name, name)
        check = result.to_verification_check(check_id="c1", name="t")
        self.assertEqual(check.status, "verified_failed")

    def test_daemon_down_is_verification_unavailable_without_running_container(self):
        fake = FakeDocker(info=lambda argv: completed(argv, 1, b"", b"Cannot connect to the Docker daemon"))
        result = IsolatedDockerSandbox(runner=fake, staging_root=self.root / "s").run_in_container(
            self.ws, ["true"],
        )
        self.assertEqual(
            (result.available, result.exit_code, result.stdout, result.stderr, result.timed_out),
            (False, None, "", "", False),
        )
        self.assertIn("Cannot connect", result.unavailable_reason)
        self.assertNotIn("run", fake.verbs())
        check = result.to_verification_check(check_id="c1", name="unit")
        self.assertEqual(check.status, "verification_unavailable")
        self.assertIn(check.status, VERIFICATION_STATUSES)
        self.assertNotEqual(check.status, "verified_passed")
        self.assertFalse((self.root / "s").exists() and any((self.root / "s").iterdir()))

    def test_missing_docker_cli_is_unavailable(self):
        def runner(argv, **kwargs):
            raise FileNotFoundError("docker")

        result = IsolatedDockerSandbox(runner=runner).run_in_container(self.ws, ["true"])
        self.assertFalse(result.available)
        self.assertEqual(
            result.to_verification_check(check_id="c", name="n").status, "verification_unavailable",
        )

    def test_missing_image_is_unavailable_not_failed(self):
        fake = FakeDocker(run=lambda argv: completed(
            argv, 125, b"", b"Unable to find image 'nope:1' locally\ndocker: pull access denied",
        ))
        result = IsolatedDockerSandbox(runner=fake, staging_root=self.root / "s").run_in_container(
            self.ws, ["true"], image="nope:1",
        )
        self.assertFalse(result.available)
        self.assertIn("Unable to find image", result.unavailable_reason)
        self.assertEqual(
            result.to_verification_check(check_id="c", name="n").status, "verification_unavailable",
        )

    def test_unavailable_raises_when_not_allowed(self):
        fake = FakeDocker(info=lambda argv: completed(argv, 1, b"", b"daemon down"))
        sandbox = IsolatedDockerSandbox(runner=fake, allow_unavailable=False)
        with self.assertRaises(DockerUnavailableError):
            sandbox.run_in_container(self.ws, ["true"])
        with self.assertRaises(DockerUnavailableError):
            IsolatedDockerSandbox(runner=fake).run_in_container(self.ws, ["true"], allow_unavailable=False)

    def test_exit_code_125_from_the_command_itself_stays_a_failure(self):
        fake = FakeDocker(run=lambda argv: completed(argv, 125, b"", b"tests exploded"))
        result = IsolatedDockerSandbox(runner=fake, staging_root=self.root / "s").run_in_container(
            self.ws, ["x"],
        )
        self.assertTrue(result.available)
        self.assertEqual(result.exit_code, 125)
        self.assertEqual(result.to_verification_check(check_id="c", name="n").status, "verified_failed")

    def test_verification_mapping_pass_and_fail(self):
        passed = ContainerExecResult(True, 0, "ok", "", False)
        failed = ContainerExecResult(True, 1, "", "boom", False)
        self.assertEqual(passed.to_verification_check(check_id="a", name="n").status, "verified_passed")
        record = failed.to_verification_check(check_id="a", name="n")
        self.assertEqual(record.status, "verified_failed")
        self.assertEqual(record.details["stderr"], "boom")

    def test_empty_command_rejected(self):
        with self.assertRaises(ValueError):
            IsolatedDockerSandbox(runner=FakeDocker()).run_in_container(self.ws, [])


if __name__ == "__main__":
    unittest.main()
