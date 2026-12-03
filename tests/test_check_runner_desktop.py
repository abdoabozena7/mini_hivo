"""Regression tests for desktop discovery and the local Studio launch boundary."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stdout
from http.client import HTTPConnection
from io import StringIO
import json
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from hivo.desktop import http_server
from hivo.desktop.runtime_service import MiniHivoDesktopService
from scripts import check, launch_studio


_REPO_ROOT = Path(__file__).resolve().parents[1]
_DESKTOP_SUITES = {
    "tests.test_check_runner_desktop",
    "tests.test_desktop_protocol_parity",
    "tests.test_redteam_streaming_replay_db",
    "tests.test_acceptance_four_journeys",
}
_LEGACY_LIVE_SUITE = "tests.test_requirement_clarification"
_STUDIO_HTML = b'<!doctype html><html><head></head><body><div id="root"></div></body></html>'


class CheckRunnerDesktopTests(unittest.TestCase):
    def test_default_discovery_includes_desktop_but_not_legacy_live_suite(self) -> None:
        modules = set(check.discover_v2_test_modules(_REPO_ROOT))

        self.assertEqual(_DESKTOP_SUITES - modules, set())
        self.assertNotIn(_LEGACY_LIVE_SUITE, modules)

    def test_desktop_flag_dispatches_desktop_without_unrelated_scopes(self) -> None:
        with patch.object(check.subprocess, "run") as run_cmd, redirect_stdout(StringIO()):
            run_cmd.return_value.returncode = 0
            result = check.main(["--desktop"])

        self.assertEqual(result, 0)
        run_cmd.assert_called_once()
        command = run_cmd.call_args.args[0]
        self.assertEqual(run_cmd.call_args.kwargs["cwd"], str(_REPO_ROOT))
        self.assertEqual(command[:3], [sys.executable, "-m", "unittest"])

        modules = set(command[3:])
        self.assertEqual(_DESKTOP_SUITES - modules, set())
        unrelated_suites = {
            "tests.test_tools_fs_read",
            "tests.test_hybrid_runner",
            "tests.test_benchmark_stage0",
            "tests.test_worklog_index",
            _LEGACY_LIVE_SUITE,
        }
        self.assertEqual(unrelated_suites & modules, set())


class StudioLaunchTests(unittest.TestCase):
    def test_windows_default_app_data_with_and_without_localappdata(self) -> None:
        home = _REPO_ROOT / "test-home"
        local_appdata = _REPO_ROOT / "test-local-appdata"
        with patch.object(launch_studio, "os") as system, patch.object(Path, "home", return_value=home):
            system.name = "nt"
            system.environ = {"LOCALAPPDATA": str(local_appdata)}
            self.assertEqual(launch_studio._default_app_data_dir(), local_appdata / "MiniHivoDesktop")
            system.environ.clear()
            self.assertEqual(launch_studio._default_app_data_dir(), home / "AppData" / "Local" / "MiniHivoDesktop")


class StudioBootstrapTests(unittest.TestCase):
    @contextmanager
    def running_server(self, **options):
        with TemporaryDirectory(dir=_REPO_ROOT, prefix=".studio-bootstrap-test-") as directory:
            root = Path(directory)
            dist = root / "dist"
            dist.mkdir()
            (dist / "index.html").write_bytes(_STUDIO_HTML)
            with (
                patch.object(http_server, "_STUDIO_DIST", dist),
                MiniHivoDesktopService(root / "app-data") as service,
                http_server.create_server(service, auth_token="fixture-local-token", **options) as server,
            ):
                thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
                thread.start()
                try:
                    yield server
                finally:
                    server.shutdown()
                    thread.join(3)

    def request(self, server, method, path, *, headers=None, body=None):
        headers = dict(headers or {})
        payload = None if body is None else json.dumps(body).encode("utf-8")
        if payload is not None:
            headers.setdefault("Content-Type", "application/json")
        with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as connection:
            connection.request(method, path, body=payload, headers=headers)
            with connection.getresponse() as response:
                return response.status, dict(response.getheaders()), response.read()

    def test_public_studio_shell_is_unmodified_even_with_legacy_query(self) -> None:
        with self.running_server(browser_bootstrap=True) as server:
            for path in ("/", "/?" + urlencode({"token": server.auth_token})):
                with self.subTest(legacy_query=path != "/"):
                    status, headers, body = self.request(server, "GET", path)
                    self.assertEqual(status, 200)
                    self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
                    self.assertEqual(body, _STUDIO_HTML)


    def test_browser_ticket_bootstraps_authenticated_health_exactly_once(self) -> None:
        ticket = secrets.token_urlsafe(32)
        origin = {"Origin": "http://127.0.0.1:1420"}
        endpoint = "/api/bootstrap-exchange"
        with self.running_server(bootstrap_ticket=ticket) as server:
            self.assertEqual(self.request(server, "GET", "/")[2], _STUDIO_HTML)
            self.assertEqual(self.request(server, "GET", endpoint)[0], 401)
            self.assertEqual(self.request(server, "GET", "/api/health")[0], 401)
            for path, headers, body, expected in (
                (endpoint, origin, {"ticket": 123}, 401),
                (endpoint, origin, {"ticket": secrets.token_urlsafe(32)}, 401),
                (endpoint, {"Origin": "https://example.invalid"}, {"ticket": ticket}, 403),
                (endpoint, {**origin, "Content-Type": "text/plain"}, {"ticket": ticket}, 400),
                (endpoint + "?unexpected=1", origin, {"ticket": ticket}, 400),
            ):
                self.assertEqual(self.request(server, "POST", path, headers=headers, body=body)[0], expected)

            def exchange():
                return self.request(server, "POST", endpoint, headers=origin, body={"ticket": ticket})

            with ThreadPoolExecutor(max_workers=2) as pool:
                requests = [pool.submit(exchange) for _ in range(2)]
                responses = sorted((request.result() for request in requests), key=lambda response: response[0])
            self.assertEqual([status for status, _, _ in responses], [200, 401])
            _, headers, body = responses[0]
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(headers["Access-Control-Allow-Origin"], origin["Origin"])
            self.assertEqual(json.loads(body), server.handshake_info.to_dict())
            auth = {"X-Hivo-Auth-Token": json.loads(body)["auth_token"]}
            self.assertEqual(self.request(server, "GET", "/api/health", headers=auth)[0], 200)
            self.assertEqual(self.request(server, "GET", "/api/health", headers={"X-Hivo-Auth-Token": ticket})[0], 401)
            self.assertEqual(exchange()[0], 401)

    def test_manual_bootstrap_mint_requires_opt_in_and_auth_and_tickets_expire(self) -> None:
        endpoint = "/api/bootstrap-ticket"
        with self.running_server() as server:
            auth = {"X-Hivo-Auth-Token": server.auth_token}
            self.assertEqual(self.request(server, "POST", endpoint, headers=auth)[0], 404)

        with patch.object(http_server, "time") as clock, self.running_server(browser_bootstrap=True) as server:
            self.assertEqual(self.request(server, "POST", endpoint)[0], 401)
            auth = {"X-Hivo-Auth-Token": server.auth_token}
            clock.monotonic.return_value = 10
            status, _, body = self.request(server, "POST", endpoint, headers=auth)
            self.assertEqual(status, 200)
            grant = json.loads(body)
            clock.monotonic.return_value += grant["expires_in"]
            self.assertEqual(self.request(server, "POST", "/api/bootstrap-exchange", body={"ticket": grant["ticket"]})[0], 401)


if __name__ == "__main__":
    unittest.main()
