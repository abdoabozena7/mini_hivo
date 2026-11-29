"""Offline tests of the grading boundary using controlled Docker replies."""

import base64
import json
import subprocess
import sys
import time
import unittest
from unittest import mock

from hivo.benchmarks import sealed_browser


_IMAGE = "sha256:" + 64 * "a"
_DIGEST = "localhost:5000/trusted/browser@sha256:" + 64 * "b"
_CONTAINER = 64 * "c"
_CHECKS = ("flow.interaction", "flow.layout.desktop", "flow.layout.mobile", "flow.regression")
_ARTIFACTS = {"index.html": b"<main>fixture</main>\r\n", "assets/app.js": b"//\xff\n"}


def _reply(*, failed=None, errored=None, missing=None, passed=None, error=None):
    checks = dict.fromkeys((name for name in _CHECKS if name != missing), "passed")
    if failed is not None:
        checks[failed] = "failed"
    if errored is not None:
        checks[errored] = "error"
    return (json.dumps({
        "checks": checks, "passed": failed is None and errored is None if passed is None else passed, "error": error,
    }) + "\n").encode("ascii")


class _Docker:
    def __init__(self):
        self.calls = []
        self.info = (0, b"linux true true true true name=seccomp,profile=builtin name=cgroupns\n")
        self.image = (0, f"linux {_IMAGE} null\n".encode("ascii"))
        self.create = (0, (_CONTAINER + "\n").encode("ascii"))
        self.start = (0, _reply())
        self.inspect = (0, f"{_CONTAINER} exited 0 0\n".encode("ascii"))
        self.remove = self.create
        self.find = self.create

    def __call__(self, args, deadline, *, data=None):
        self.calls.append((args, data))
        if args[:2] == ("info", "--format"):
            return self.info
        if args[:2] == ("image", "inspect"):
            return self.image
        if args[0] != "container":
            raise AssertionError(args)
        response = {
            "create": self.create, "start": self.start, "inspect": self.inspect,
            "rm": self.remove, "ls": self.find,
        }[args[1]]
        if isinstance(response, Exception):
            raise response
        return response


class SealedBrowserTests(unittest.TestCase):
    def run_with(self, docker, **overrides):
        params = dict(image=_IMAGE, artifacts=_ARTIFACTS, oracle="fixture.cjs", required_checks=_CHECKS)
        params.update(overrides)
        with mock.patch.object(sealed_browser, "_docker", side_effect=docker):
            return sealed_browser.run_sealed_browser(**params)

    def assert_quarantined(self, result, error):
        self.assertEqual(result, {"status": "quarantined", "checks": {}, "passed": False, "error": error})

    def test_create_is_sealed_and_only_explicit_exact_bytes_cross_stdin(self):
        docker = _Docker()
        docker.start = (0, _reply(failed="flow.layout.mobile"))
        verdict = self.run_with(docker, image=_DIGEST)
        self.assertEqual(verdict, {
            "status": "failed", "error": None, "passed": False,
            "checks": {name: "failed" if name == "flow.layout.mobile" else "passed" for name in _CHECKS},
        })
        info, image, create, start, inspect, remove = docker.calls
        self.assertEqual(info[0][0], "info")
        self.assertEqual(image[0][-1], _DIGEST)
        args, data = create
        self.assertIsNone(data)
        self.assertEqual(args[-2:], (_IMAGE, "/opt/hivo-browser/oracles/fixture.cjs"))
        self.assertTrue({
            "--pull=never", "--runtime=runc", "--network=none", "--read-only", "--cap-drop=ALL",
            "--user=65534:65534", "--security-opt=no-new-privileges", "--log-driver=none",
            "--memory=768m", "--memory-swap=768m", "--pids-limit=256", "--cpus=1", "--shm-size=64m",
            "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=96m,nr_inodes=8192,mode=1777",
            "--no-healthcheck", "--env=HTTP_PROXY=", "--env=https_proxy=", "--entrypoint=node", "--interactive",
        } <= set(args))
        self.assertFalse(any(arg.startswith(("--mount", "--volume", "--env-file", "--privileged", "--device")) for arg in args))
        self.assertEqual(start[0], ("container", "start", "--attach", "--interactive", _CONTAINER))
        sent = json.loads(start[1])
        self.assertEqual(set(sent), {"artifacts"})
        self.assertEqual({name: base64.b64decode(value) for name, value in sent["artifacts"].items()}, _ARTIFACTS)
        self.assertEqual(inspect[0][-1], _CONTAINER)
        self.assertEqual(remove, (("container", "rm", "--force", "--volumes", _CONTAINER), None))

    def test_invalid_images_names_artifacts_or_budgets_never_reach_docker(self):
        for overrides in (
            {"image": "trusted/browser:latest"},
            {"image": "--privileged@sha256:" + 64 * "a"},
            {"image": "sha256:" + 63 * "a"},
            {"oracle": "/tmp/fixture.cjs"},
            {"oracle": "../../candidate.js"},
            {"oracle": "node -p process.env"},
            {"artifacts": {}},
            {"artifacts": {"../index.html": b"x"}},
            {"artifacts": {"/index.html": b"x"}},
            {"artifacts": {"C:\\index.html": b"x"}},
            {"artifacts": {"scripts//app.js": b"x"}},
            {"artifacts": {".hidden.js": b"x"}},
            {"artifacts": {"style.css": "x"}},
            {"artifacts": {"image.svg": b"x"}},
            {"artifacts": {"Index.html": b"one", "index.html": b"two"}},
            {"artifacts": {"base.js": b"file", "base.js/other.js": b"child"}},
            {"artifacts": {f"{i}.js": b"x" for i in range(33)}},
            {"artifacts": {"script.js": b"x" * (512 * 1024 + 1)}},
            {"artifacts": {f"{i}.js": b"x" * (512 * 1024) for i in range(5)}},
            {"required_checks": ()},
            {"required_checks": (_CHECKS[0], _CHECKS[0])},
            {"required_checks": _CHECKS[0]},
            {"timeout_sec": float("nan")},
            {"timeout_sec": 121},
            {"timeout_sec": 0},
            {"timeout_sec": True},
        ):
            with self.subTest(field=tuple(overrides)):
                docker = _Docker()
                error = "invalid_image" if "image" in overrides else "invalid_input"
                self.assert_quarantined(self.run_with(docker, **overrides), error)
                self.assertEqual(docker.calls, [])

    def test_image_with_volume_or_unsupported_daemon_is_never_started(self):
        docker = _Docker()
        docker.info = (0, b"linux true true false true name=seccomp,profile=builtin\n")
        self.assert_quarantined(self.run_with(docker), "docker_isolation_unavailable")
        self.assertEqual(len(docker.calls), 1)

        docker = _Docker()
        docker.image = (0, f'linux {_IMAGE} {{"/unbounded":{{}}}}\n'.encode("ascii"))
        self.assert_quarantined(self.run_with(docker), "invalid_image_profile")
        self.assertEqual([args[0] for args, _ in docker.calls], ["info", "image"])

    def test_bad_stdout_or_incomplete_evidence_cannot_score(self):
        valid = _reply()
        docker = _Docker()
        self.assertEqual(self.run_with(docker), {
            "status": "passed", "passed": True, "checks": dict.fromkeys(_CHECKS, "passed"), "error": None,
        })
        for raw, error in (
            (b"", "invalid_stdout"),
            (b"\xff\n", "invalid_stdout"),
            (valid.rstrip(b"\n"), "invalid_stdout"),
            (valid + b"untrusted browser log\n", "invalid_stdout"),
            (b'{"passed":true,' + valid[1:], "invalid_stdout"),
            (valid.replace(b'true', b'1'), "invalid_stdout"),
            (_reply(errored=_CHECKS[0]), "check_error"),
            (_reply(failed=_CHECKS[0], passed=True), "invalid_stdout"),
            (_reply(missing=_CHECKS[0]), "missing_checks"),
            (_reply(passed=False, error="browser_unavailable"), "browser_unavailable"),
            (_reply(passed=False, error="secret grader detail"), "invalid_stdout"),
        ):
            with self.subTest(error=error, output_size=len(raw)):
                docker = _Docker()
                docker.start = (0, raw)
                self.assert_quarantined(self.run_with(docker), error)
                self.assertEqual(docker.calls[-1][0], ("container", "rm", "--force", "--volumes", _CONTAINER))

    def test_timeout_failed_exit_and_unverified_cleanup_cannot_score(self):
        for start, state, remove, error in (
            (sealed_browser._BoundaryError("timeout"), None, None, "timeout"),
            ((8, _reply()), None, None, "grader_exit_error"),
            ((0, _reply()), (0, f"{_CONTAINER} running 10 0\n".encode("ascii")), None, "grader_exit_unconfirmed"),
            ((0, _reply()), None, (1, b"private Docker error"), "cleanup_failed"),
        ):
            with self.subTest(error=error):
                docker = _Docker()
                docker.start = start
                if state is not None:
                    docker.inspect = state
                if remove is not None:
                    docker.remove = remove
                self.assert_quarantined(self.run_with(docker), error)
                self.assertEqual(docker.calls[-1][0], ("container", "rm", "--force", "--volumes", _CONTAINER))

    def test_lost_create_reply_searches_by_run_label_and_exact_name(self):
        docker = _Docker()
        docker.create = (1, b"daemon reply lost")
        self.assert_quarantined(self.run_with(docker), "container_create_failed")
        create, find, remove = (args for args, _ in docker.calls[-3:])
        name, label = create[3], create[5]
        self.assertTrue(name.startswith("hivo-sealed-browser-"))
        self.assertEqual(label.split("=", 1)[1], name.removeprefix("hivo-sealed-browser-"))
        self.assertEqual(find, (
            "container", "ls", "--all", "--quiet", "--no-trunc", "--filter",
            f"label={label}", "--filter", f"name=^/{name}$",
        ))
        self.assertEqual(remove, ("container", "rm", "--force", "--volumes", _CONTAINER))

        docker.find = (0, f"{_CONTAINER}\n{'d' * 64}\n".encode("ascii"))
        docker.calls.clear()
        self.assert_quarantined(self.run_with(docker), "cleanup_failed")
        self.assertEqual(docker.calls[-1][0][:2], ("container", "ls"))

        docker.create = sealed_browser._BoundaryError("timeout")
        docker.find = (0, b"")
        docker.calls.clear()
        self.assert_quarantined(self.run_with(docker), "cleanup_failed")
        self.assertEqual(docker.calls[-1][0][:2], ("container", "ls"))

    def test_stdio_limits_do_not_depend_on_docker_process_cooperation(self):
        popen = subprocess.Popen
        for script, data, timeout, error in (
            ("import sys; sys.stdout.buffer.write(b'x' * 1048576)", None, 5, "stdout_limit"),
            ("import time; time.sleep(20)", b"x" * 1048576, 0.2, "timeout"),
        ):
            with self.subTest(error=error), mock.patch.object(
                sealed_browser.subprocess, "Popen",
                side_effect=lambda args, **kwargs: popen([sys.executable, "-B", "-c", script], **kwargs),
            ):
                with self.assertRaisesRegex(sealed_browser._BoundaryError, f"^{error}$"):
                    sealed_browser._docker(("unused",), time.monotonic() + timeout, data=data)


if __name__ == "__main__":
    unittest.main()
